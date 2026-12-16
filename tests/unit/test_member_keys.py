"""Group member keys (api/main.py _member_key, _backfill_member_keys): the key
a group's member set is found by, and the one-time keying of groups made
before keys existed. No database needed: a fake connection stands in for
MariaDB. Run from the repo root with the API's dependencies:

    python3 tests/unit/test_member_keys.py
"""
import asyncio
import hashlib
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

import main  # noqa: E402


class FakeConn:
    def __init__(self, rows, keyed=False):
        self.rows = rows          # (group_id, role) of current members of active groups
        self.keyed = keyed        # does any group already have a member key?
        self.updates = []

    async def fetchval(self, sql, *args):
        return 1 if self.keyed else None

    async def fetch(self, sql, *args):
        return [{"group_id": g, "role": r} for g, r in self.rows]

    async def execute(self, sql, *args):
        self.updates.append(args)

    @asynccontextmanager
    async def transaction(self):
        yield


class MemberKey(unittest.TestCase):
    def test_is_sha256_of_sorted_roles_joined_with_commas(self):
        # The same value as SQL's SHA2(GROUP_CONCAT(role ORDER BY role SEPARATOR ','), 256).
        self.assertEqual(main._member_key(["b-role", "a-role"]),
                         hashlib.sha256(b"a-role,b-role").hexdigest())

    def test_order_and_repeats_do_not_matter(self):
        self.assertEqual(main._member_key(["c", "a", "b", "a"]), main._member_key(["a", "b", "c"]))

    def test_different_sets_differ(self):
        self.assertNotEqual(main._member_key(["a", "b"]), main._member_key(["a", "bc"]))


class Backfill(unittest.TestCase):
    def run_backfill(self, conn):
        asyncio.run(main._backfill_member_keys(conn))
        return {group_id: key for key, group_id in conn.updates}

    def test_keys_every_group(self):
        conn = FakeConn([(1, "a"), (1, "b"), (2, "a")])
        self.assertEqual(self.run_backfill(conn),
                         {1: main._member_key(["a", "b"]), 2: main._member_key(["a"])})

    def test_duplicate_member_set_keys_only_the_lowest_group(self):
        conn = FakeConn([(3, "a"), (3, "b"), (5, "b"), (5, "a"), (7, "c")])
        self.assertEqual(sorted(self.run_backfill(conn)), [3, 7])

    def test_does_nothing_once_any_group_is_keyed(self):
        conn = FakeConn([(1, "a")], keyed=True)
        self.assertEqual(self.run_backfill(conn), {})


if __name__ == "__main__":
    unittest.main()
