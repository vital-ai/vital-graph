"""A cross-process signal that a large write is in flight, so maintenance can wait.

Write-performance plan, maintenance contention (`planning/planning_performance/
uw_write_random_key_locality_plan.md`, P1.5). A large write is slow because
its index pages are mostly not in memory. When the maintenance job scans a
whole space at the same moment, it pushes even more of them out, and the write
gets slower again. On one production install, 22 of the 24 decision writes
still over 30 s without the histogram rebuild had started during a maintenance
cycle of 60 s or more.

THE SIGNAL. A write of at least `VG_MAINTENANCE_YIELD_MIN_QUADS` quads takes a
SHARED transaction-level advisory lock on one fixed key, inside its own
transaction. It is released at commit or rollback, so it lasts exactly as long
as the write and can never leak. Shared locks do not conflict with each other
and nothing ever takes this key exclusively, so taking it never waits.

The maintenance job counts the holders in `pg_locks` before each step and, if
there are any, waits (`maintenance_job.MaintenanceJob._yield_to_writes`). It
works across processes and instances, because every writer and the job share
the database.

The key uses the two-int4 form (`classid`, `objid`), which `pg_locks` keeps
apart from every single-bigint advisory lock VitalGraph takes elsewhere.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

#: 'VGWR'. Must fit a signed int4.
LOCK_CLASS = 0x56475752
LOCK_OBJ = 1

MIN_QUADS = int(os.getenv("VG_MAINTENANCE_YIELD_MIN_QUADS", "1000"))

_HOLDERS_SQL = """
    SELECT count(*) FROM pg_locks
    WHERE locktype = 'advisory' AND granted
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND classid::bigint = $1 AND objid::bigint = $2 AND objsubid = 2"""


async def mark_large_write(conn, n_quads: int) -> bool:
    """Announce a write of `n_quads` on `conn`, for the rest of its transaction.

    Call it inside the write's transaction. Returns whether it did. Below
    `MIN_QUADS`, or with `MIN_QUADS <= 0`, it does nothing.
    """
    if MIN_QUADS <= 0 or n_quads < MIN_QUADS:
        return False
    await conn.execute("SELECT pg_advisory_xact_lock_shared($1, $2)",
                       LOCK_CLASS, LOCK_OBJ)
    return True


async def large_writes_in_flight(conn) -> int:
    """How many transactions on this database are in a large write right now."""
    n = await conn.fetchval(_HOLDERS_SQL, LOCK_CLASS, LOCK_OBJ)
    # Anything but a count (a stand-in connection) reads as none: a wrong
    # "busy" would hold maintenance back for nothing.
    return n if isinstance(n, int) and not isinstance(n, bool) else 0
