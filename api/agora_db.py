"""MariaDB access for the relay: a thin, asyncpg-shaped layer over aiomysql, so
main.py keeps its `pool.acquire()` / `conn.fetch*` / `conn.transaction()` shape
and only the SQL dialect differs.

What it does for callers:
  * `$1, $2` placeholders (repeats and any order are fine) become `%s`.
  * Rows come back as dicts. DATETIME(6) columns hold UTC, so naive datetimes
    coming out are made UTC-aware, and aware datetimes going in are converted
    to naive UTC. main.py keeps using timezone-aware datetimes throughout.
  * `execute()` returns the matched-row count (CLIENT.FOUND_ROWS, so an UPDATE
    that leaves a row unchanged still counts, as in Postgres); `insert()`
    returns the AUTO_INCREMENT id.
  * `retry_on_db_error` re-runs a whole request handler after a deadlock.

DATABASE_URL: mysql://user:password@host:3306/dbname   (TLS is optional; plain by default)
  with TLS: ...[?ssl=true][&ssl_ca=/path/ca.pem]
[&ssl_cert=/path/client.pem&ssl_key=/path/client-key.pem]
(`mariadb://` is accepted too). Percent-encode any of @ / : % in the password,
or leave it out of the URL and put it in DATABASE_PASSWORD, which wins.
Message ids come from AUTO_INCREMENT, and the mail watch's "highest message_id
seen" cursor needs them to keep growing, so point every API instance at a
single writer.
"""
import asyncio
import functools
import logging
import os
import re
import ssl
import time
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

import aiomysql
import pymysql
from pymysql.constants import CLIENT

log = logging.getLogger("uvicorn.error")

_PARAM = re.compile(r"\$(\d+)")

# Errors after which the transaction is known to have rolled back, so re-running
# the handler cannot double-apply it: 1213 deadlock, 1205 lock wait timeout,
# 1047 server not ready, 1020 "record has changed since last read" (a write
# conflict under innodb_snapshot_isolation, seen on a busy replicated
# database). Each is raised by a statement, before COMMIT, so the failing
# transaction() rolls back. A handler with one transaction re-runs cleanly;
# the one that commits several (POST /sweep/run, one per thread) re-plans
# from what is committed, so finished threads are not acted on twice. Lost
# connections (2006/2013) are deliberately NOT retried: if the COMMIT had
# already succeeded, a retry would post the message twice. Stale pooled
# connections are handled before the handler runs (see Pool.acquire).
_RETRYABLE_CODES = {1213, 1205, 1047, 1020}
# Startup DDL can also collide with another replica's DDL (1061 duplicate key name).
_DDL_RETRYABLE = _RETRYABLE_CODES | {1061}


def ph(start: int, n: int) -> str:
    """`$start,$start+1,...` for an IN (...) list of n values."""
    return ",".join(f"${i}" for i in range(start, start + n))


def _to_db(v):
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(timezone.utc).replace(tzinfo=None)
    return v


def _translate(sql: str, args: tuple):
    if not args:
        return sql, None
    order: list[int] = []

    def sub(m):
        order.append(int(m.group(1)) - 1)
        return "%s"

    out = _PARAM.sub(sub, sql.replace("%", "%%"))
    return out, tuple(_to_db(args[i]) for i in order)


def _row(r: dict) -> dict:
    return {
        k: (v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) and v.tzinfo is None else v)
        for k, v in r.items()
    }


class Conn:
    def __init__(self, raw: aiomysql.Connection):
        self._c = raw

    async def _exec(self, sql: str, args: tuple, want: str):
        q, a = _translate(sql, args)
        async with self._c.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(q, a)
            if want == "all":
                return [_row(r) for r in await cur.fetchall()]
            if want == "one":
                r = await cur.fetchone()
                return _row(r) if r is not None else None
            if want == "rowcount":
                return cur.rowcount
            return cur.lastrowid

    async def fetch(self, sql: str, *args) -> list[dict]:
        return await self._exec(sql, args, "all")

    async def fetchrow(self, sql: str, *args) -> Optional[dict]:
        return await self._exec(sql, args, "one")

    async def fetchval(self, sql: str, *args):
        r = await self._exec(sql, args, "one")
        return next(iter(r.values())) if r else None

    async def execute(self, sql: str, *args) -> int:
        """Matched-row count."""
        return await self._exec(sql, args, "rowcount")

    async def insert(self, sql: str, *args) -> int:
        """Runs an INSERT and returns the new AUTO_INCREMENT id."""
        return await self._exec(sql, args, "insert")

    @asynccontextmanager
    async def transaction(self, isolation: Optional[str] = None, readonly: bool = False):
        """BEGIN ... COMMIT (ROLLBACK on any exception). `isolation` applies to
        this transaction only, e.g. "repeatable_read" for a consistent
        multi-query snapshot. The pool's default is InnoDB's REPEATABLE READ."""
        if isolation:
            await self.execute("SET TRANSACTION ISOLATION LEVEL " + isolation.replace("_", " ").upper())
        await self.execute("START TRANSACTION READ ONLY" if readonly else "START TRANSACTION")
        try:
            yield self
        except BaseException:
            try:
                await self._c.rollback()
            except Exception:
                log.warning("rollback failed (connection lost?); re-raising the original error")
            raise
        else:
            await self._c.commit()


class Pool:
    """aiomysql pool that rebuilds itself when its TLS files change on disk, so
    a rotated client certificate / CA bundle is picked up without a restart.

    The rebuild runs in a background task, never in a request: requests keep
    using the current pool until the new one is open, then new acquires go to the
    new pool and the old one drains and closes."""

    def __init__(self, make_kwargs, watched: list[str]):
        self._make_kwargs = make_kwargs
        self._watched = watched
        self._p: Optional[aiomysql.Pool] = None
        self._stamp: tuple = ()
        self._reload_task: Optional[asyncio.Task] = None
        self._draining: set = set()
        self._next_reload_try = 0.0

    def _stat(self) -> tuple:
        out = []
        for f in self._watched:
            try:
                out.append(os.stat(f).st_mtime_ns)  # follows symlinks (mounted Secrets)
            except OSError:
                out.append(None)
        return tuple(out)

    async def _open(self) -> aiomysql.Pool:
        return await aiomysql.create_pool(**self._make_kwargs())

    def _maybe_reload(self) -> None:
        if not self._watched or (self._reload_task and not self._reload_task.done()):
            return
        if self._stat() == self._stamp or time.monotonic() < self._next_reload_try:
            return
        self._reload_task = asyncio.create_task(self._reload())

    async def _reload(self) -> None:
        stamp = self._stat()
        try:
            new = await self._open()
        except Exception as e:  # files may be mid-rotation: keep serving, retry shortly
            self._next_reload_try = time.monotonic() + 10
            log.error("TLS files changed but the new pool failed to open (%s); keeping the current one", e)
            return
        old, self._p, self._stamp = self._p, new, stamp
        log.info("TLS files changed; database pool rebuilt with the new certificates")
        old.close()  # idle connections close now, busy ones as they are released
        t = asyncio.create_task(old.wait_closed())
        self._draining.add(t)
        t.add_done_callback(self._draining.discard)

    @asynccontextmanager
    async def acquire(self):
        self._maybe_reload()
        # If the pool is swapped while this call is queued on the old one, the
        # old pool raises "closing"; go again on the new pool.
        for attempt in (1, 2):
            pool = self._p
            cm = pool.acquire()
            try:
                raw = await cm.__aenter__()
                break
            except RuntimeError:
                if attempt == 2 or pool is self._p:
                    raise
        try:
            # A pooled connection can have been dropped by a server restart or
            # a proxy idle timeout; reconnect instead of failing.
            await raw.ping(reconnect=True)
            yield Conn(raw)
        finally:
            await cm.__aexit__(None, None, None)

    async def close(self) -> None:
        if self._reload_task and not self._reload_task.done():
            self._reload_task.cancel()
        if self._p is not None:
            self._p.close()
            await self._p.wait_closed()
        for t in list(self._draining):
            await t


def _ssl_context(q: dict):
    wants_tls = q.get("ssl", ["false"])[0].lower() in ("1", "true", "yes")
    if not (q.get("ssl_ca") or q.get("ssl_cert") or wants_tls):
        return None
    # Verifies the server certificate and hostname; ssl_cert/ssl_key add a
    # client certificate for servers that require one. ssl_check_hostname=false
    # keeps the certificate-chain check but skips the name match (only for a
    # server whose certificate names don't cover the host you connect to).
    ctx = ssl.create_default_context(cafile=q["ssl_ca"][0] if q.get("ssl_ca") else None)
    if q.get("ssl_check_hostname", ["true"])[0].lower() in ("0", "false", "no"):
        ctx.check_hostname = False
    if q.get("ssl_cert"):
        ctx.load_cert_chain(q["ssl_cert"][0], q.get("ssl_key", [None])[0])
    return ctx


async def create_pool(url: str, min_size: int = 1, max_size: int = 4, wait_seconds: int = 60) -> Pool:
    u = urlparse(url)
    if u.scheme not in ("mysql", "mariadb"):
        raise ValueError(f"DATABASE_URL must be mysql://... (got scheme {u.scheme!r})")
    q = parse_qs(u.query)

    def make_kwargs() -> dict:
        return dict(
            host=u.hostname or "localhost",
            port=u.port or 3306,
            user=unquote(u.username or ""),
            password=os.environ.get("DATABASE_PASSWORD") or unquote(u.password or ""),
            db=(u.path or "/").lstrip("/"),
            minsize=min_size,
            maxsize=max_size,
            autocommit=True,
            charset="utf8mb4",
            client_flag=CLIENT.FOUND_ROWS,
            init_command="SET time_zone = '+00:00'",
            pool_recycle=280,
            connect_timeout=10,
            ssl=_ssl_context(q),  # re-read from disk on every (re)build
        )

    pool = Pool(make_kwargs, [f for k in ("ssl_ca", "ssl_cert", "ssl_key") for f in q.get(k, [])])
    # The DB may still be starting (compose, or a pod scheduled before it).
    for attempt in range(1, max(1, wait_seconds // 2) + 1):
        try:
            pool._stamp = pool._stat()
            pool._p = await pool._open()
            return pool
        except (FileNotFoundError, PermissionError, ssl.SSLError):
            raise  # a missing/unreadable/invalid certificate file won't fix itself
        except (pymysql.err.OperationalError, OSError) as e:
            if attempt * 2 >= wait_seconds:
                raise
            log.warning("database not ready (%s); retrying in 2s", e)
            await asyncio.sleep(2)
    raise RuntimeError("unreachable")


_CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+`?(\w+)`?", re.I)
_CREATE_INDEX = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+`?(\w+)`?\s+ON\s+`?(\w+)`?", re.I)
_ALTER_TABLE = re.compile(r"ALTER\s+TABLE\s+`?(\w+)`?", re.I)
_ADD_COLUMN_CLAUSE = re.compile(r"\s*ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+`?(\w+)`?", re.I)


def _split_clauses(text: str) -> list[str]:
    """Splits an ALTER TABLE's clauses on top-level commas (a comma inside
    parentheses, like DECIMAL(10,2), belongs to the column definition)."""
    out, depth, cur = [], 0, []
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            out.append("".join(cur)); cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [c for c in out if c.strip()]


async def _already_applied(conn: "Conn", stmt: str) -> bool:
    """True if this DDL statement would be a no-op. Some database setups
    replicate DDL to every node and briefly block other clients while it runs, so
    a start with nothing to change must not send any, not even an IF NOT EXISTS."""
    m = _CREATE_TABLE.match(stmt)
    if m:
        return bool(await conn.fetchval(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = $1", m.group(1)))
    m = _CREATE_INDEX.match(stmt)
    if m:
        return bool(await conn.fetchval(
            "SELECT 1 FROM information_schema.statistics WHERE table_schema = DATABASE() "
            "AND table_name = $1 AND index_name = $2 LIMIT 1", m.group(2), m.group(1)))
    m = _ALTER_TABLE.match(stmt)
    if m:
        clauses = _split_clauses(stmt[m.end():])
        cols = [_ADD_COLUMN_CLAUSE.match(c) for c in clauses]
        if clauses and all(cols):
            # Every clause is "ADD COLUMN IF NOT EXISTS ...": skip only if all exist.
            for c in cols:
                if not await conn.fetchval(
                        "SELECT 1 FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = $1 AND column_name = $2", m.group(1), c.group(1)):
                    return False
            return True
    return False


async def apply_schema(conn: Conn, path: Path) -> int:
    """Applies schema.sql, skipping any DDL that is already in place. Returns
    the number of DDL statements actually sent (0 on an up-to-date database).
    Every statement must stay idempotent (IF NOT EXISTS / INSERT IGNORE)."""
    text = "\n".join(l for l in path.read_text().splitlines() if not l.strip().startswith("--"))
    sent = 0
    for stmt in (s.strip() for s in text.split(";")):
        if not stmt or await _already_applied(conn, stmt):
            continue
        is_ddl = stmt.split(None, 1)[0].upper() in ("CREATE", "ALTER", "DROP", "RENAME", "TRUNCATE")
        for attempt in range(1, 6):
            try:
                with warnings.catch_warnings():
                    # INSERT IGNORE of a row that already exists (the seeded
                    # 'operator' role) is a server warning, expected on every
                    # restart; don't print it.
                    warnings.filterwarnings("ignore", message="Duplicate entry", category=pymysql.err.Warning)
                    await conn.execute(stmt)
                sent += is_ddl
                break
            except pymysql.err.MySQLError as e:
                code = e.args[0] if e.args and isinstance(e.args[0], int) else None
                if code not in _DDL_RETRYABLE or attempt == 5:
                    raise
                log.warning("schema statement hit DB error %s (attempt %d); retrying", code, attempt)
                await asyncio.sleep(0.5 * attempt)
    log.info("schema applied: %d DDL statement(s) sent", sent)
    return sent


def retry_on_db_error(fn, attempts: int = 3):
    """Decorator for request handlers: re-run the whole handler (its
    transaction has been rolled back) on a retryable DB error, such as a
    deadlock."""

    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        for attempt in range(1, attempts + 1):
            try:
                return await fn(*a, **kw)
            except pymysql.err.MySQLError as e:
                code = e.args[0] if e.args and isinstance(e.args[0], int) else None
                if code not in _RETRYABLE_CODES or attempt == attempts:
                    raise
                log.warning("retrying %s after DB error %s (attempt %d)", fn.__name__, code, attempt)
                await asyncio.sleep(0.05 * attempt)

    return wrapper
