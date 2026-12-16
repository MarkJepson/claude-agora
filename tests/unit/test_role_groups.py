"""GET /roles/{role}/groups (api/main.py role_groups): every group the role
is in, with its members and active threads, read live. A group with no
active threads is still listed, with its members. No database needed: a fake
pool stands in for MariaDB. Run from the repo root with the API's
dependencies:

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

# What the thread query returns: one row per active thread, and one row with
# a NULL thread for a group that has none.
ROWS = [
    {"group_id": 1, "thread_id": 10, "topic": "first"},
    {"group_id": 1, "thread_id": 11, "topic": "second"},
    {"group_id": 2, "thread_id": None, "topic": None},
    {"group_id": 3, "thread_id": 30, "topic": "third"},
]
# What the member query returns: one row per current member.
MEMBERS = [
    {"group_id": 1, "role": "a"},
    {"group_id": 1, "role": "r"},
    {"group_id": 2, "role": "b"},
    {"group_id": 2, "role": "c"},
    {"group_id": 2, "role": "r"},
    {"group_id": 3, "role": "r"},
]


class FakeConn:
    def __init__(self, pool):
        self.pool = pool

    async def fetchval(self, sql, *args):
        return 1 if self.pool.role_exists else None

    async def fetch(self, sql, *args):
        return self.pool.members if "o.role" in sql else self.pool.rows


class FakePool:
    def __init__(self, rows=(), members=(), role_exists=True):
        self.rows = list(rows)
        self.members = list(members)
        self.role_exists = role_exists

    @asynccontextmanager
    async def acquire(self):
        yield FakeConn(self)


def get(pool):
    main.pool = pool
    return asyncio.run(main.role_groups("r"))


class RoleGroups(unittest.TestCase):
    def test_groups_with_members_and_threads(self):
        out = get(FakePool(ROWS, MEMBERS))
        self.assertEqual(out["role"], "r")
        self.assertEqual(out["groups"][0], {
            "group_id": 1, "members": ["a", "r"],
            "threads": [{"thread_id": 10, "topic": "first"},
                        {"thread_id": 11, "topic": "second"}]})

    def test_group_with_no_active_threads_is_listed_with_members(self):
        out = get(FakePool(ROWS, MEMBERS))
        self.assertEqual([g["group_id"] for g in out["groups"]], [1, 2, 3])
        self.assertEqual(out["groups"][1], {"group_id": 2, "members": ["b", "c", "r"],
                                            "threads": []})

    def test_no_groups(self):
        self.assertEqual(get(FakePool())["groups"], [])

    def test_unknown_role_is_404(self):
        with self.assertRaises(HTTPException) as e:
            get(FakePool(role_exists=False))
        self.assertEqual(e.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
