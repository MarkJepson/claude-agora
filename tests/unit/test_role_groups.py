"""GET /roles/{role}/groups (api/main.py role_groups): the role's groups and
their active threads, read live. A group with no active threads is left out
unless include_empty is set. No database needed: a fake pool stands in for
MariaDB. Run from the repo root with the API's dependencies:

    python3 tests/unit/test_role_groups.py
"""
import asyncio
import os
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

_here = Path(__file__).resolve()
for _d in [p / "api" for p in _here.parents] + [Path("/app")]:
    if (_d / "main.py").exists():
        sys.path.insert(0, str(_d))
        break
os.environ.setdefault("DATABASE_URL", "mysql://unused@localhost/unused")
from fastapi import HTTPException  # noqa: E402

import main  # noqa: E402

# What the LEFT JOIN returns: one row per active thread, and one row with a
# NULL thread for a group that has none.
ROWS = [
    {"group_id": 1, "thread_id": 10, "topic": "first"},
    {"group_id": 1, "thread_id": 11, "topic": "second"},
    {"group_id": 2, "thread_id": None, "topic": None},
    {"group_id": 3, "thread_id": 30, "topic": "third"},
]


class FakeConn:
    def __init__(self, pool):
        self.pool = pool

    async def fetchval(self, sql, *args):
        return 1 if self.pool.role_exists else None

    async def fetch(self, sql, *args):
        return self.pool.rows


class FakePool:
    def __init__(self, rows=(), role_exists=True):
        self.rows = list(rows)
        self.role_exists = role_exists

    @asynccontextmanager
    async def acquire(self):
        yield FakeConn(self)


def get(pool, **kw):
    main.pool = pool
    return asyncio.run(main.role_groups("r", **kw))


class RoleGroups(unittest.TestCase):
    def test_leaves_out_groups_with_no_active_threads(self):
        out = get(FakePool(ROWS))
        self.assertEqual(out["role"], "r")
        self.assertEqual([g["group_id"] for g in out["groups"]], [1, 3])
        self.assertEqual(out["groups"][0]["threads"],
                         [{"thread_id": 10, "topic": "first"},
                          {"thread_id": 11, "topic": "second"}])

    def test_include_empty_lists_every_group(self):
        out = get(FakePool(ROWS), include_empty=True)
        self.assertEqual([(g["group_id"], len(g["threads"])) for g in out["groups"]],
                         [(1, 2), (2, 0), (3, 1)])

    def test_no_groups(self):
        self.assertEqual(get(FakePool())["groups"], [])

    def test_unknown_role_is_404(self):
        with self.assertRaises(HTTPException) as e:
            get(FakePool(role_exists=False))
        self.assertEqual(e.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
