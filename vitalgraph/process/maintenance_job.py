"""
Maintenance Job — periodic ANALYZE / VACUUM scoring and execution.

Runs every N minutes (default 5). Each cycle:
1. Queries pg_stat_user_tables for all space tables
2. Scores each space independently for ANALYZE need and VACUUM need
3. Runs at most one AnalyzeOp and one VacuumOp per cycle (possibly different spaces)
4. Records results in the process table
5. Optionally runs cleanup of old process records (once per day)

NEED GATES — run only where there is work (`issues/236`):
- ANALYZE: n_mod_since_analyze >= max(10,000, 2% of live rows), or never analyzed
- VACUUM:  n_dead_tup         >= max(10,000, 2% of live rows), or never vacuumed
  (the fraction is `issues/270`: PostgreSQL's autovacuum covers the big tables)

Applied TWICE, because the pick is per space and the work is per table:
1. `_pick_worst_for_*` chooses a space that has work; staleness ORDERS the
   candidates (inside the score) but no longer makes one eligible.
2. `_tables_needing` then drops that space's tables that have nothing to do, so
   churn in a 40-row `_datatype` cannot drag a 24 GB `_rdf_quad` through a pass.

These were previously CONJUNCTIONS — "skip if fresh AND recent" — which made
elapsed time sufficient to schedule work on a table that had not changed by one
row. Production had absorbed 32,115 ANALYZEs and 13,696 VACUUMs across three
idle fixture spaces on that basis.
"""

import asyncio
import hashlib
import logging
import os
import platform
import socket
import contextvars
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import asyncpg
from ..db.connection_config import require
from vitalgraph.db.sparql_sql.space_names import space_id_for_prefix, space_prefix
# The default graph's context is never registered (`graph_registry`'s one
# carve-out), so the registration watch must not report it as unlisted.
from vitalgraph.db.sparql_sql.default_graph import DEFAULT_GRAPH_URI

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Need thresholds — the ONLY thing that makes maintenance eligible (`issues/236`)
# ---------------------------------------------------------------------------
ANALYZE_MOD_THRESHOLD = 10_000       # run only at or above this many mods
VACUUM_DEAD_THRESHOLD = 10_000       # run only at or above this many dead tuples

# ...AND A FRACTION OF THE TABLE (`issues/270`). The absolute floor alone meant
# "every cycle" on a big table: the main KG space's 79M-row quad table was
# re-ANALYZEd 57 times in 24 hours at 0.02% modified, each pass reading ~2.1 GB
# (statistics target 1000) in ~46 s on a database at its IOPS limit, and
# VACUUMed every cycle at 10,000 dead tuples. PostgreSQL's own autovacuum is on
# and table-relative (production: analyze at 0.5%, vacuum at 1%); it never got
# the chance (autoanalyze_count 0), because this job always got there first. At
# 2% it does: autovacuum keeps the big tables, and this job still covers small
# tables and anything never analyzed.
ANALYZE_SCALE_FACTOR = float(os.getenv("VG_ANALYZE_SCALE_FACTOR", "0.02"))
VACUUM_SCALE_FACTOR = float(os.getenv("VG_VACUUM_SCALE_FACTOR", "0.02"))


def analyze_floor(live_rows: int) -> float:
    """Modifications that make a table (or space) due for ANALYZE."""
    return max(ANALYZE_MOD_THRESHOLD, ANALYZE_SCALE_FACTOR * (live_rows or 0))


def vacuum_floor(live_rows: int) -> float:
    """Dead tuples that make a table (or space) due for VACUUM."""
    return max(VACUUM_DEAD_THRESHOLD, VACUUM_SCALE_FACTOR * (live_rows or 0))


# ---------------------------------------------------------------------------
# Per-step timings on the cycle line (`issues/353`)
# ---------------------------------------------------------------------------
# The completion line used to carry only the cycle total, so finding where a
# production cycle's time went took a 26-minute `pg_stat_activity` sampler
# (`issues/349`). Steps at or above the threshold are listed, slowest first;
# the rest are counted, so a quiet cycle stays one short line.
STEP_LOG_THRESHOLD_S = float(os.getenv("VG_MAINTENANCE_STEP_LOG_THRESHOLD_S", "1"))
_step_clock = time.monotonic


# PER SPACE, INSIDE A STEP. A step loops over every space, so its total cannot
# say which space it went on, and `entity_slot_sort_integrity` alone covers the
# shortfall split AND the coverage sweep (`issues/350`). `run()` sets a dict
# here for the cycle; a step's loop records into it through `timed_spaces`.
# Unset outside a cycle (a direct `trigger_maintenance`, a test), so recording
# is then a no-op.
_cycle_parts: contextvars.ContextVar[Optional[Dict[str, float]]] = \
    contextvars.ContextVar("vg_maintenance_cycle_parts", default=None)


def timed_spaces(part: str, space_ids):
    """Iterate *space_ids*, adding each loop body's wall time to ``part[space]``.

    A generator so a loop needs one changed line and none of its ``continue``s
    or ``except``s move: the time between yielding a space and being asked for
    the next one IS that space's loop body. ``finally`` covers ``break`` and a
    raise out of the body (the generator is closed as the loop unwinds).
    """
    parts = _cycle_parts.get()
    for sid in space_ids:
        t = _step_clock()
        try:
            yield sid
        finally:
            if parts is not None:
                key = f"{part}[{sid}]"
                parts[key] = parts.get(key, 0.0) + (_step_clock() - t)


def format_step_timings(timings: Dict[str, float],
                        threshold_s: Optional[float] = None) -> str:
    """``"slot:98.1s,stats_recompute:12.0s,+9 under 1s"`` from a step->seconds map."""
    th = STEP_LOG_THRESHOLD_S if threshold_s is None else threshold_s
    slow = sorted(((n, t) for n, t in timings.items() if t >= th),
                  key=lambda nt: -nt[1])
    parts = [f"{n}:{t:.1f}s" for n, t in slow]
    rest = len(timings) - len(slow)
    if rest:
        parts.append(f"+{rest} under {th:g}s")
    return ",".join(parts) or "none"


def _live_rows(row) -> int:
    """`n_live_tup` from a stats row, 0 when the row does not carry it."""
    try:
        return int(row["n_live_tup"] or 0)
    except (KeyError, IndexError, TypeError):
        return 0

# DELETED, not merely unused: `ANALYZE_STALENESS_MINUTES` (10) and
# `VACUUM_STALENESS_MINUTES` (30). They were the second half of a conjunction
# that let elapsed time schedule work on an unchanged table, and leaving them
# defined would invite exactly that reading back. Staleness still orders the
# queue — `minutes_since` inside the scores — it just cannot create work.

# The stats coverage audit, the `pruned` semantics and the oversized-pair
# sample went with `_run_stats_integrity` and `_run_stats_prune`
# (`issues/142`). There is nothing left to audit: `recompute_stats_tables`
# derives the table from the quads in one statement, so it cannot disagree
# with them, and absence means exactly one thing. STATS_COVERAGE_RATIO,
# STATS_OVERSIZED_SAMPLE and the STATS_MAX_ROW_COUNT import all described a
# world with two writers and a flag licensing absence; none of it survives.

# Timeouts for the MAINTENANCE connections, which are not the read path's.
#
# A deployment can set `statement_timeout` at the database or parameter-group
# level, and every session inherits it — including the short-lived psycopg
# connections this module opens for ANALYZE / VACUUM. Measured on production
# 2026-09-01 with a 60s parameter-group default: `VACUUM {space}_rdf_quad` was
# killed on 223 of 244 attempts (91%), 3.7 hours of cancelled VACUUM per day on
# a 2-vCPU instance, while the job logged "VACUUM complete" each time.
#
# The cost is NOT the heap. That table's visibility map was already 96.9%
# all-visible, so the heap scan is ~20k pages; the time goes to index cleanup
# over 18 GB across nine indexes, which is proportional to index size and does
# not shrink after a successful pass. A read-shaped fence can never fit it.
#
# BOUNDED rather than 0. Zero is defensible — there is no caller waiting on a
# VACUUM — but it removes the only thing that would stop a pathological run,
# and a generous explicit bound fails loudly once instead of silently every six
# minutes. Override per deployment if a table outgrows it.
MAINTENANCE_STATEMENT_TIMEOUT_MS = int(
    os.environ.get("VG_MAINTENANCE_STATEMENT_TIMEOUT_MS", 15 * 60 * 1000))
# The database-level `lock_timeout` is a read-path guard too (production sets
# 10s via ALTER DATABASE). VACUUM takes ShareUpdateExclusive and does not block
# readers or writers, so waiting a little longer for it is cheap.
MAINTENANCE_LOCK_TIMEOUT_MS = int(
    os.environ.get("VG_MAINTENANCE_LOCK_TIMEOUT_MS", 60 * 1000))

# Parallel workers for the maintenance connections' queries. Unset: the
# database's own `max_parallel_workers_per_gather`, unchanged. A full-space
# recompute was seen running as 3 sessions at once on production, which reads
# that much faster and evicts that much more of a concurrent write's index
# pages. 0 makes each maintenance query a single reader: gentler, but longer,
# so check the longest step still fits MAINTENANCE_STATEMENT_TIMEOUT_MS first
# (write-performance plan P1.5).
_MPW = os.environ.get("VG_MAINTENANCE_MAX_PARALLEL_WORKERS", "").strip()
MAINTENANCE_MAX_PARALLEL_WORKERS: Optional[int] = int(_MPW) if _MPW else None

# Yield to large writes (`db/sparql_sql/write_activity.py`, plan P1.5). Before
# each step, and before each space of the full-space steps, the job waits while
# any large write is in flight, polling every YIELD_POLL_S, for at most
# YIELD_MAX_WAIT_S per wait. Bounded so a steady stream of writes cannot starve
# maintenance; 0 turns yielding off. A statement already running is not
# paused: this only holds the NEXT step back.
YIELD_MAX_WAIT_S = float(os.environ.get("VG_MAINTENANCE_YIELD_MAX_S", "120"))
YIELD_POLL_S = float(os.environ.get("VG_MAINTENANCE_YIELD_POLL_S", "1"))


def connect_maintenance_sync(cfg: Dict[str, Any]):
    """A psycopg autocommit connection carrying the maintenance fences.

    The fences are set by `SET` right after connecting, NOT through libpq's
    `options` startup parameter. PgBouncer does not forward `options`, and
    CloudNativePG's Pooler always lists it in `ignore_startup_parameters`, so
    through the pooler the connection succeeded with the settings silently
    dropped: ANALYZE / VACUUM ran on the role's read-path fences (60 s / 10 s)
    and large VACUUMs were cancelled again (`issues/136`). A session-level
    `SET` holds through a session-mode pooler and on a direct connection
    alike. Nothing runs on the connection before the two `SET`s.
    """
    import psycopg
    conn = psycopg.connect(
        host=require(cfg, 'host'),
        port=require(cfg, 'port'),
        dbname=require(cfg, 'database'),
        user=require(cfg, 'username'),
        password=require(cfg, 'password'),
        autocommit=True,
    )
    try:
        conn.execute(f"SET statement_timeout = {MAINTENANCE_STATEMENT_TIMEOUT_MS}")
        conn.execute(f"SET lock_timeout = {MAINTENANCE_LOCK_TIMEOUT_MS}")
        if MAINTENANCE_MAX_PARALLEL_WORKERS is not None:
            conn.execute("SET max_parallel_workers_per_gather = "
                         f"{int(MAINTENANCE_MAX_PARALLEL_WORKERS)}")
    except BaseException:
        conn.close()
        raise
    return conn

@asynccontextmanager
async def maintenance_timeouts(conn):
    """Raise the read-path fences for maintenance work, then restore.

    Applies to REPAIRS as well as probes, and the name says so because the
    previous one -- `probe_timeouts` -- was read literally: `issues/149`'s fix
    raised the budget on the drift probe and left the BACKFILL it gates running
    on the read path's fences. The probe then completed, correctly reported a
    2.7M-row gap, triggered the repair, and the repair died:

        3 x  canceling statement due to statement timeout   (60s, on the INSERT)
        43 x LockNotAvailableError                          (10s lock_timeout)

    so `entity_slot_sort` crept 26.5k -> 40k instead of reaching ~2.83M. A gate
    that is fixed while the thing behind it is not looks exactly like a fixed
    gate.

    RAISES BOTH FENCES, matching `connect_maintenance_sync`. The first version
    raised only `statement_timeout`, which is why the backfill lost 43 lock
    races at the read path's 10s: a 133s walk-INSERT cannot hold to a fence
    sized for user queries.

    The probes run on the shared pool, which carries the read path's
    `statement_timeout` (60s on prod). That is a fence for USER queries; a probe
    is maintenance and should get the maintenance budget, exactly as
    `connect_maintenance_sync` gives it to ANALYZE/VACUUM.

    Not academic. `entity_slot_sort_drift` computes its expected count with the
    full unseeded `WITH RECURSIVE frame_walk`, measured at **76s on prod against
    a 60s limit** — so it has never once completed, and the bare `except` around
    it read the timeout as "not a KG space" and skipped the repair every cycle
    for months. The table it should have been backfilling is 0.6% populated
    (`issues/144`), which is why the entity listing page is O(total).

    Restores explicitly rather than trusting the pool's reset, so the raised
    budget cannot outlive the probe on a connection handed to a user query.
    """
    prev_stmt = await conn.fetchval("SHOW statement_timeout")
    prev_lock = await conn.fetchval("SHOW lock_timeout")
    prev_par = None
    if MAINTENANCE_MAX_PARALLEL_WORKERS is not None:
        prev_par = await conn.fetchval("SHOW max_parallel_workers_per_gather")
    await conn.execute(
        f"SET statement_timeout = {MAINTENANCE_STATEMENT_TIMEOUT_MS}")
    await conn.execute(
        f"SET lock_timeout = {MAINTENANCE_LOCK_TIMEOUT_MS}")
    if prev_par is not None:
        await conn.execute("SET max_parallel_workers_per_gather = "
                           f"{int(MAINTENANCE_MAX_PARALLEL_WORKERS)}")
    try:
        yield conn
    finally:
        try:
            await conn.execute(f"SET statement_timeout = '{prev_stmt}'")
            await conn.execute(f"SET lock_timeout = '{prev_lock}'")
            if prev_par is not None:
                await conn.execute(
                    f"SET max_parallel_workers_per_gather = '{prev_par}'")
        except Exception:  # pragma: no cover - abort path
            logger.debug("could not restore timeouts to %s / %s",
                         prev_stmt, prev_lock)


def log_probe_failure(probe: str, space_id: str, exc: BaseException) -> None:
    """Report a drift probe that failed for a reason other than "no table".

    Every one of these probes used to sit under a bare `except Exception:
    continue` whose comment asserted the cause was a non-KG space. Skipping is
    still the right ACTION -- a probe that cannot answer must not trigger a
    repair -- but asserting the reason hid a permanent, total failure of the
    repair path behind a comment about a benign one (`issues/144`). Skipping
    quietly and skipping *knowingly* are different things.

    A TIMEOUT also backs the probe off for this space (`issues/270`), so the
    next cycle does not repeat a scan that has just proved too long to finish.
    """
    if is_timeout(exc):
        delay = note_probe_timeout(probe, space_id)
        logger.warning(
            "%s: drift probe TIMED OUT for %s (%s: %s) — skipping this space, so "
            "its derived table will NOT be repaired; backing off %.0f min before "
            "trying again",
            probe, space_id, type(exc).__name__, exc, delay / 60.0)
        return
    logger.warning(
        "%s: drift probe FAILED for %s (%s: %s) — skipping this space, so its "
        "derived table will NOT be repaired this cycle",
        probe, space_id, type(exc).__name__, exc, exc_info=True)


# Edge-table integrity: resync {space}_edge when it has drifted behind rdf_quad
# (edges inserted via a path that didn't sync it). Drift = hasEdgeSource quads
# minus edge rows; resync when it exceeds both an absolute and a relative floor.
EDGE_DRIFT_MIN_ABS = 1_000           # ignore drift below this many edges
EDGE_DRIFT_MIN_PCT = 0.01            # ...and below this fraction of edges

# frame_slot drift BELOW those floors is still backfilled once it has persisted
# this many consecutive cycles (`issues/263`): rows a write is still deriving
# clear within a cycle, a residue does not. Per process, like the schedules.
FRAME_SLOT_RESIDUE_CYCLES = 3
_frame_slot_residue_cycles: Dict[str, int] = {}
# Space -> the drift at which a backfill inserted nothing. Not retried until the
# drift changes, so an unrepairable gap costs one scan, not one per cycle.
_frame_slot_residue_futile: Dict[str, int] = {}


def frame_slot_repair_text(space_id: str, expected: int, actual: int,
                           orphan_rate: float) -> str:
    """What to do about a `frame_slot` integrity finding, chosen by WHAT is wrong.

    `issues/263` made the text depend on orphans, so a handful of missing rows
    stopped recommending the blocking rebuild. `issues/268`: it then sent a
    SURPLUS to the backfill too, because only orphans were tested, and a backfill
    only ever inserts. Three cases, three remedies.
    """
    if orphan_rate > 0.0:
        return ("Orphaned rows need the rebuild, which blocks frame-slot queries "
                f"while it runs: `scripts/migrate_frame_slot_table.py --space "
                f"{space_id} --apply`.")
    if actual < expected:
        return ("Missing rows only: the frame_slot backfill repairs this (above "
                "the drift floor at once, below it after "
                f"{FRAME_SLOT_RESIDUE_CYCLES} cycles). If it persists, run "
                "`backfill_frame_slot_table` for the space — not the rebuild, "
                "which blocks frame-slot queries.")
    return ("Extra rows and no orphans: rows whose slot no longer qualifies (its "
            "role or entity changed, or it lost `hasKGSlotType`). The backfill "
            "only inserts and cannot fix this; the maintenance sweep "
            "(`cleanup_stale_frame_slot`) removes such rows a bounded batch per "
            "cycle. If it persists across cycles, the rebuild does it at once, "
            "but blocks frame-slot queries while it runs.")

# Value histograms: rebuild a space once a predicate's row count has moved this
# far from the count its histogram was built at.
#
# Deliberately far above the read path's DRIFT_EPSILON (0.02). That one decides
# whether a shape probe is worth a QUERY; this decides whether seconds of
# rebuild are worth spending, and at 2% a busy space would rebuild constantly.
# 0.50 is chosen against the measured curve rather than by feel: growth is
# CORRECTED by scaling to at least 3.00x with the error flat at the histogram's
# own resolution, so waiting this long costs accuracy only for a genuine shape
# change — and a shape change is WITHDRAWN at read time, not served wrong. So
# the cost of a late rebuild is exact counts, never a bad estimate.
VALUE_STATS_DRIFT_THRESHOLD = 0.50
# Above this fraction of sampled edge rows referencing vanished quads, the table
# is stale rather than incomplete. Set high because a partially-backfilled table
# has a genuinely low orphan rate; only a wholesale mismatch should trip it.
EDGE_ORPHAN_STALE_PCT = 0.5
# Fraction of edge rows with no edge_type_uuid worth mentioning. Informational
# only: a NULL means the row will not match a TYPED traversal, which is most
# often just an un-backfilled column after the migration that added it. It is
# not a staleness signal — see the note at the log site.
EDGE_UNTYPED_WARN_PCT = 0.01

# Below this fraction of a type's entities being present in
# {space}_entity_slot_sort, warn: queries sorting that type cannot use the
# derived table. Deliberately low -- this is not a drift threshold, it is a
# "the fast path does not exist for this type" alarm, and the case it was
# written for measured 1.05% (`issues/149`).
ENTITY_COVERAGE_MIN_RATIO = 0.90

# ...and at least this many entities short before it is worth saying anything.
#
# Without a floor a single uncovered entity — production has exactly one, a
# `KGEntityType_KGEntity` node at 0 of 1 — trips the ratio at 0% and warns
# every cycle forever, while a batch selects it, derives nothing (it has no
# frame/slot chain) and leaves it absent. That is a permanent false alarm
# wrapped around a permanent no-op. A type nobody can sort 25 rows of is not a
# missing fast path.
ENTITY_COVERAGE_MIN_SHORTFALL = int(
    os.environ.get("VG_ENTITY_COVERAGE_MIN_SHORTFALL", "50"))

# Client-side bound for maintenance probes AND repairs, in seconds.
#
# asyncpg's pool sets `command_timeout=60`, which fires in the DRIVER and is
# untouched by `SET statement_timeout` -- so `probe_timeouts` alone raised only
# the server half and the driver still abandoned the call at 60s with a bare
# `TimeoutError`. `entity_slot_sort_drift` measures 97-133s on a 45M-quad space,
# so it had never once completed on production and the backfill it gates had
# never run (`issues/149`). Matched to the maintenance budget, not to the read
# path's.
PROBE_CLIENT_TIMEOUT_S = MAINTENANCE_STATEMENT_TIMEOUT_MS / 1000.0

# Spaces to sweep for orphans per cycle. Each pass examines a bounded window and
# costs real time (~12 s per 100k rows), so this trades convergence speed for a
# predictable cycle length. Unswept spaces are re-queued, not dropped.
_SWEEP_SPACES_PER_CYCLE = 2

# Cleanup
CLEANUP_RETENTION_DAYS = 30
_SECONDS_PER_DAY = 86_400

# Vector index REINDEX thresholds
VECTOR_REINDEX_DEAD_RATIO = 0.20     # reindex if dead_tup / n_live_tup > 20%
VECTOR_REINDEX_MIN_DEAD = 1_000      # skip if fewer dead tuples than this
VECTOR_REINDEX_COOLDOWN_HOURS = 24   # skip if reindexed within this many hours


# --- issues/143: watch cadence is not repair cadence -------------------------
#
# The maintenance cycle runs every 300s. Measured on prod over 46 minutes, the
# job accounted for 87% of all slow database time and 38% of wall-clock -- ~115s
# of sequential scans inside every 300s cycle, on a 4 vCPU box. Two of those
# scans are pure WATCHES: they write nothing, they only log a warning, and they
# re-derive their answer from the whole table every single cycle.
#
#     grouping self-link (typeless probe)   38.6s max, ~35s/cycle across spaces
#     graph registration                    same shape
#
# The self-link typeless probe's own comment says its finding is "unexplained,
# which is precisely why it is worth watching". A watch whose finding has
# occurred once, ever, does not belong on a five-minute loop -- and the cost is
# not just CPU: these scan the quad table and evict the buffer cache that the
# read path depends on, which is the mechanism behind the same listing query
# taking 1,216ms and 11,187ms an hour apart.
#
# Repairs keep the 300s cadence. Only watches are slowed, and the first cycle
# after a restart always runs them, so a fresh deploy still gets a full report.
WATCH_INTERVAL_S = float(os.getenv("VITALGRAPH_WATCH_INTERVAL_S", "3600"))
# Missing schema indexes (`issues/156`) cost one catalog query per space and
# turn every query into a scan, so they are checked more often than the hourly
# watches.
SPACE_INDEX_CHECK_INTERVAL_S = float(os.getenv("VITALGRAPH_SPACE_INDEX_CHECK_S", "900"))

_watch_last_run: Dict[Tuple[str, str], float] = {}


def _cardinality_is_single(uri: str) -> bool:
    """True only when the ontology positively says the property is single-valued.

    Three states collapsed to a boolean deliberately at the CALL site, not here:
    unknown returns False, because "the ontology has no opinion" is a reason to
    leave a predicate alone rather than to police it.
    """
    if uri == "http://vital.ai/ontology/vital-core#vitaltype":
        return True          # structural: one type URI per object, no trait class
    try:
        from vital_ai_vitalsigns.vitalsigns import VitalSigns
        cls = VitalSigns().get_registry().get_vitalsigns_property_class(uri)
        if cls is None:
            return False
        return not bool(getattr(cls, "multiple_values", False))
    except Exception:
        return False


def should_run_watch(name: str, space_id: str,
                     interval_s: Optional[float] = None,
                     now: Optional[float] = None) -> bool:
    """True when this read-only watch is due for *space_id*.

    Deliberately per (watch, space): one space being due does not drag the
    others along, which spreads the cost across cycles instead of spiking it.

    `time.monotonic` rather than wall-clock, so a clock adjustment cannot make a
    watch either fire every cycle or never fire again.
    """
    key = (name, space_id)
    t = time.monotonic() if now is None else now
    last = _watch_last_run.get(key)
    if last is not None and (t - last) < (
            WATCH_INTERVAL_S if interval_s is None else interval_s):
        return False
    _watch_last_run[key] = t
    return True


# --- Per-space recompute schedule, phase-offset by space id ------------------
#
# The recompute is a GROUP BY over the whole quad table. Running several at once
# is safe from a LOCKING standpoint -- the tables are per-space and TRUNCATE
# takes its AccessExclusiveLock on one space only -- but they share a buffer
# cache, and that is the resource the P1 was about: prod's working set (11.21GB)
# already exceeds shared_buffers (7.69GB), so N concurrent full scans evict the
# read path's cache N times faster.
#
# So the spaces are not coordinated and not queued. Each gets its OWN schedule,
# running on a long interval with a start time offset by a hash of its space id.
# Independent schedules spread across the interval rarely coincide, which gets
# the spread without a central round-robin, a queue, or a concurrency limit --
# and nothing needs to know how many spaces there are.
#
# THE HASH MUST BE STABLE ACROSS PROCESSES. Python's built-in `hash()` is salted
# per interpreter (PYTHONHASHSEED), so two instances would compute different
# offsets for the same space and the offsets would move on every restart --
# which is precisely the clustering this exists to avoid. blake2b is stable.
#
# WALL CLOCK, not `time.monotonic`, unlike `should_run_watch` above. A phase
# offset is only meaningful against a shared epoch, and monotonic's origin is
# arbitrary per process. The cost is that a clock adjustment can make a space
# run twice or skip an interval; a recompute is idempotent and the next one is
# an interval away, so that is the cheaper failure.
STATS_RECOMPUTE_INTERVAL_S = float(
    os.getenv("VITALGRAPH_STATS_RECOMPUTE_INTERVAL_S", "3600"))

# Wall-clock a cycle will spend recomputing before deferring the rest. Due
# spaces that do not fit keep their slot and are picked up next cycle, so this
# bounds a cycle without dropping work. Deferrals are LOGGED: a silent cap reads
# as "everything was covered" when it was not.
STATS_RECOMPUTE_CYCLE_BUDGET_S = float(
    os.getenv("VITALGRAPH_STATS_RECOMPUTE_CYCLE_BUDGET_S", "120"))

_recompute_slot: Dict[str, int] = {}

# `edge_fanout` on its own slot and its own interval. Longer than the stats one
# because the statistic is a property of the SCHEMA — how much one traversal
# step multiplies rows, per (edge type, relation type, direction) — and that
# moves with the shape of the data rather than with its volume.
#
# It is refreshed rather than maintained incrementally, deliberately:
# `compute_edge_fanout` records avg, p99 and max per bucket, so keeping it
# current under every write would mean maintaining a DISTRIBUTION on the write
# path. Its own docstring rejects that and says a periodic recompute is enough —
# the gap this closes is that no periodic anything existed. Before this, the
# table was rebuilt only by an explicit admin resync, a data import, or the bulk
# loader, so ordinary CRUD drifted it with nothing to notice.
EDGE_FANOUT_INTERVAL_S = float(
    os.getenv("VITALGRAPH_EDGE_FANOUT_INTERVAL_S", "21600"))    # 6h

_edge_fanout_slot: Dict[str, int] = {}


def edge_fanout_due(space_id: str, interval_s: Optional[float] = None,
                    now: Optional[float] = None) -> bool:
    """True when *space_id* has entered a new edge-fanout interval."""
    iv = EDGE_FANOUT_INTERVAL_S if interval_s is None else interval_s
    t = time.time() if now is None else now
    last = _edge_fanout_slot.get(space_id)
    return last is None or _recompute_slot_of(space_id, iv, t) != last


def mark_edge_fanout_done(space_id: str, interval_s: Optional[float] = None,
                          now: Optional[float] = None) -> None:
    iv = EDGE_FANOUT_INTERVAL_S if interval_s is None else interval_s
    t = time.time() if now is None else now
    _edge_fanout_slot[space_id] = _recompute_slot_of(space_id, iv, t)


def recompute_phase_offset(space_id: str, interval_s: float) -> float:
    """Where in the interval this space runs, in [0, interval_s).

    Deterministic in the space id alone, so every instance and every restart
    agrees without any shared state.
    """
    digest = hashlib.blake2b(space_id.encode("utf-8"), digest_size=8).digest()
    return (int.from_bytes(digest, "big") % 10_000_000) / 10_000_000 * interval_s


def _recompute_slot_of(space_id: str, interval_s: float, now: float) -> int:
    return int((now - recompute_phase_offset(space_id, interval_s)) // interval_s)


def stats_recompute_due(space_id: str, interval_s: Optional[float] = None,
                        now: Optional[float] = None) -> bool:
    """True when *space_id* has entered a new interval since it last ran.

    Does NOT consume the slot -- `mark_stats_recompute_done` does. They are
    separate because a due space can be deferred by the cycle budget, and a
    deferred space has to stay due or it waits a whole interval for work it was
    already scheduled for.
    """
    iv = STATS_RECOMPUTE_INTERVAL_S if interval_s is None else interval_s
    t = time.time() if now is None else now
    last = _recompute_slot.get(space_id)
    return last is None or _recompute_slot_of(space_id, iv, t) != last


def mark_stats_recompute_done(space_id: str, interval_s: Optional[float] = None,
                              now: Optional[float] = None) -> None:
    """Record that this space has been handled for its current interval."""
    iv = STATS_RECOMPUTE_INTERVAL_S if interval_s is None else interval_s
    t = time.time() if now is None else now
    _recompute_slot[space_id] = _recompute_slot_of(space_id, iv, t)


def reset_stats_recompute_schedule() -> None:
    """Test hook: forget every space's schedule."""
    _recompute_slot.clear()


# --- issues/150: an O(graph) probe must not run when nothing changed ---------
#
# `entity_slot_sort_drift` computes `expected` with the full unseeded
# `WITH RECURSIVE frame_walk`. Measured on production 2026-09-03, AFTER 478fa06
# gave it the maintenance budget:
#
#     durations: 216s, 216s, 122s, 303s, 252s, 59s, 256s
#     DUTY CYCLE = 54% of wall-clock inside this ONE probe
#
# Before 478fa06 asyncpg's `command_timeout=60` killed it at 60s. That was a bug
# -- it meant the probe never completed and the backfill never ran -- but it was
# also accidentally BOUNDING the damage. Removing the fence without gating the
# cadence turned "fails fast every cycle" into "runs for four minutes every
# cycle", sequential-scanning the quad table and evicting the read path's cache.
# A user query measured 1.5s when the probe was idle and 58s when it was not.
#
# The gate is CHANGED DATA, not a clock. If no quads were written, drift cannot
# have changed, and re-deriving it is pure waste. `n_tup_ins + n_tup_upd +
# n_tup_del` is monotonic and survives ANALYZE, unlike `n_mod_since_analyze`
# which resets and would make this fire constantly.
#
# UNCONVERGED WORK OVERRIDES THE GATE. The backfill only ADDs, so a 2.7M-row
# gap takes many passes. Gating on writes alone would skip those passes on a
# quiet space and strand the table half-filled forever -- the same "looks fixed,
# repairs nothing" outcome this whole line of work has been about.
_probe_watermark: Dict[Tuple[str, str], int] = {}
_probe_unconverged: Dict[Tuple[str, str], bool] = {}

# --- issues/349: the write gate cannot close on a space written every cycle ---
#
# `issues/343` put the slot-sort shortfall split behind the gate above. It fixed
# the quiet spaces and none of the busy one: production's main KG space is
# written continuously (61,426 quad rows in 10 minutes, 2026-11-25; every other
# space 0), so "changed since last cycle" was true every cycle and its 98-248 s
# split still ran every cycle. Sampling `pg_stat_activity` over a production
# cycle put maintenance statements at 69 % of wall-clock, and the probes listed
# below at ~62 % of that.
#
# So a MINIMUM INTERVAL per (probe, space), on top of the write gate, for the
# probes that only WARN or REPAIR rows the write path already keeps in sync. A
# delay of up to the interval delays a warning, or a repair of a write-path miss;
# no read depends on these having run.
#
# OPT-IN, by name, deliberately. `entity_slot_sort_coverage` is NOT here: it
# records the coverage markers and whole-space blocks that decide whether the
# fast sort and filter paths serve a type, and delaying it can serve them on
# stale coverage. `stats_recompute` has its own per-space schedule.
#
# UNCONVERGED WORK STILL OVERRIDES: a pass that repaired rows or failed part-way
# runs again next cycle, interval or not (`issues/343`'s convergence rule).
#
# While held by the interval the watermark is NOT advanced, so writes made during
# the interval still count as new when it ends. In memory, like the gate: a
# restart runs each probe once.
PROBE_MIN_INTERVAL_S = float(
    os.getenv("VG_MAINTENANCE_PROBE_MIN_INTERVAL_S", "21600"))   # 6h; 0 = off
INTERVAL_GATED_PROBES = frozenset({
    "entity_slot_sort_row_shortfall",
    "edge_table_drift",
    "frame_slot_integrity",
    "frame_entity_drift",
    # `issues/356`: the edge probe's two report-only anti-joins
    # (dangling endpoints, unreachable frames/slots), ~113 s on the main KG.
    "edge_referential",
})
#: (probe, space) -> monotonic time the gate last opened
_probe_last_open: Dict[Tuple[str, str], float] = {}
#: test seam
_probe_clock = time.monotonic


async def probe_data_changed(conn, space_id: str, probe: str) -> bool:
    """True when *probe* should re-derive for *space_id*.

    False when the probe last reported no outstanding work AND either the quad
    table is unchanged since it last ran, or (for `INTERVAL_GATED_PROBES`) it
    ran less than `PROBE_MIN_INTERVAL_S` ago.
    """
    key = (probe, space_id)
    now = _probe_clock()
    if _probe_unconverged.get(key):
        _probe_last_open[key] = now
        return True
    if probe in INTERVAL_GATED_PROBES and PROBE_MIN_INTERVAL_S > 0:
        last = _probe_last_open.get(key)
        if last is not None and now - last < PROBE_MIN_INTERVAL_S:
            return False   # watermark untouched: these writes count later
    try:
        wm = await conn.fetchval(
            "SELECT COALESCE(n_tup_ins,0) + COALESCE(n_tup_upd,0) "
            "     + COALESCE(n_tup_del,0) "
            "FROM pg_stat_user_tables WHERE relname = $1",
            f"{space_prefix(space_id)}_rdf_quad")
    except Exception:
        _probe_last_open[key] = now
        return True  # cannot tell -> do the work
    if wm is None:
        _probe_last_open[key] = now
        return True
    prev = _probe_watermark.get(key)
    _probe_watermark[key] = int(wm)
    # `pg_stat_reset()` moves the counter DOWN; != is the honest test, and it
    # fails toward running.
    changed = prev is None or int(wm) != prev
    if changed:
        _probe_last_open[key] = now
    return changed


def mark_probe_converged(space_id: str, probe: str, converged: bool) -> None:
    """Record whether *probe* still has outstanding work for *space_id*."""
    _probe_unconverged[(probe, space_id)] = not converged


def reset_probe_gate() -> None:
    """Test seam; also forces a full re-derive on the next cycle."""
    _probe_watermark.clear()
    _probe_unconverged.clear()
    _probe_last_open.clear()
    _probe_failures.clear()


# A PROBE THAT TIMES OUT IS BACKED OFF (`issues/270`). Neither gate above stops
# a probe that failed: the watermark keeps moving on a written space, and a
# failure never marks it converged, so the identical full scan ran again every
# cycle. Production, 2026-10-16: `edge_integrity` on the main KG space (79M
# quads) hit its statement timeout 59 times in 48 hours, each a ~2-minute scan
# that produced nothing, on a database already at its IOPS limit.
#
# Only TIMEOUTS back off. Any other failure (a bug, a missing column) is cheap
# to retry and must keep shouting. The delay doubles per consecutive timeout up
# to a cap, and one success clears it, so a space that shrinks or quiets down
# recovers with no intervention. In memory, like the gate: a restart retries.
PROBE_FAILURE_BACKOFF_S = float(os.getenv("VG_PROBE_FAILURE_BACKOFF_S", "3600"))
PROBE_FAILURE_BACKOFF_MAX_S = float(os.getenv("VG_PROBE_FAILURE_BACKOFF_MAX_S", "86400"))
#: (probe, space) -> (consecutive timeouts, monotonic time it may run again)
_probe_failures: Dict[Tuple[str, str], Tuple[int, float]] = {}


def is_timeout(exc: BaseException) -> bool:
    """A server-side statement timeout or a client-side (driver) timeout."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    return isinstance(exc, asyncpg.QueryCanceledError)


def note_probe_timeout(probe: str, space_id: str) -> float:
    """Record a timeout for *probe* on *space_id*; return the back-off in seconds."""
    n = _probe_failures.get((probe, space_id), (0, 0.0))[0] + 1
    delay = min(PROBE_FAILURE_BACKOFF_MAX_S, PROBE_FAILURE_BACKOFF_S * 2 ** (n - 1))
    _probe_failures[(probe, space_id)] = (n, time.monotonic() + delay)
    return delay


def probe_backed_off(probe: str, space_id: str) -> Optional[float]:
    """Seconds until *probe* may run on *space_id* again, or None if it may run now."""
    entry = _probe_failures.get((probe, space_id))
    if entry is None:
        return None
    remaining = entry[1] - time.monotonic()
    return remaining if remaining > 0 else None


def clear_probe_backoff(probe: str, space_id: str) -> None:
    """A probe that completed is no longer backed off."""
    _probe_failures.pop((probe, space_id), None)


def reset_watch_schedule() -> None:
    """Test seam; also what a caller would use to force a full sweep."""
    _watch_last_run.clear()


def _get_instance_id() -> str:
    """Resolve instance identifier: ECS task ID → hostname fallback."""
    # ECS task metadata v4
    meta_uri = os.environ.get("ECS_CONTAINER_METADATA_URI_V4")
    if meta_uri:
        try:
            import urllib.request, json
            with urllib.request.urlopen(meta_uri + "/task", timeout=2) as resp:
                data = json.loads(resp.read())
                task_arn = data.get("TaskARN", "")
                # arn:aws:ecs:region:account:task/cluster/task-id
                return task_arn.rsplit("/", 1)[-1] if "/" in task_arn else task_arn
        except Exception:
            pass
    return socket.gethostname()


def _log_table_op_outcome(command: str, space_id: str,
                          completed: int, attempted: int) -> None:
    """Log a table-loop outcome, and do NOT call a partial run complete.

    `_sync_run_tables` catches per table, so one table failing returns a lower
    count and the caller used to log "VACUUM complete: tables=6" at INFO either
    way. On production that read as 244 clean runs a day while the ONE table
    that mattered was the one missing from the count — the failure was a WARNING
    several lines above and nothing tied them together.
    """
    if completed < attempted:
        logger.error("%s INCOMPLETE: space=%s %d/%d tables — see the warnings "
                     "above for which failed", command, space_id, completed,
                     attempted)
    else:
        logger.info("%s complete: space=%s tables=%d", command, space_id,
                    completed)


def _latest(a, b):
    """The later of two nullable timestamps, or whichever is set, or None."""
    if a is None:
        return b
    if b is None:
        return a
    return a if a > b else b


class MaintenanceJob:
    """
    Evaluates ANALYZE and VACUUM needs across all spaces and executes
    at most one of each per cycle.

    Also handles process-record cleanup (once per day).
    """

    def __init__(self, pool, process_tracker=None, postgresql_config: Optional[Dict] = None):
        """
        Args:
            pool: asyncpg connection pool (used for lightweight async ops).
            process_tracker: Optional ProcessTracker for recording results.
            postgresql_config: PostgreSQL connection dict (host, port, database,
                username, password).  When provided, ANALYZE / VACUUM / stats
                queries run in a background thread via a dedicated psycopg
                sync connection so they never block the event loop.
        """
        self._pool = pool
        self._tracker = process_tracker
        self._pg_config = postgresql_config
        # Spaces this deployment has declared exempt from maintenance
        # (issues/112 option 3). Empty unless set; see _drop_excluded.
        self._excluded = {
            sid.strip() for sid in
            os.environ.get("VG_MAINTENANCE_EXCLUDE_SPACES", "").split(",")
            if sid.strip()
        }
        if self._excluded:
            logger.info("MaintenanceJob: %d space(s) exempt from maintenance: %s",
                        len(self._excluded), ", ".join(sorted(self._excluded)))
        self._instance_id = _get_instance_id()
        self._last_cleanup: Optional[float] = None
        # Spaces already warned about a trigram index without its pending-list
        # limit (`_run_trgm_pending_clean`); once per process, not per cycle.
        self._trgm_limit_reported: set = set()

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(self) -> Dict:
        """Execute one maintenance cycle. Returns summary dict."""
        summary: Dict = {"analyze": None, "vacuum": None, "cleanup": False,
                         "vector_reindex": None, "value_stats": None,
                         "aborted": None}
        # Seconds per step, in run order (`issues/353`). A dict, not a list of
        # pairs, so a step that runs twice accumulates rather than duplicates.
        timings: Dict[str, float] = {}
        parts: Dict[str, float] = {}
        summary["step_timings"] = timings
        summary["space_timings"] = parts
        parts_token = _cycle_parts.set(parts)
        start = time.monotonic()

        try:
            stats = await self._timed(timings, "fetch_space_stats", self._fetch_space_stats())
            if not stats:
                logger.info("MaintenanceJob: no space tables found, skipping")
                _cycle_parts.reset(parts_token)
                return summary

            logger.info(
                "MaintenanceJob: scored %d space(s): %s",
                len(stats),
                ", ".join(
                    f"{sid}(mods={s['n_mod_since_analyze']}, dead={s['n_dead_tup']})"
                    for sid, s in stats.items()
                ),
            )

            # --- ANALYZE ---
            analyze_space = self._pick_worst_for_analyze(stats)
            if analyze_space:
                summary["analyze"] = await self._timed(timings, f"analyze({analyze_space})", self._run_analyze(analyze_space))

            # --- VACUUM ---
            vacuum_space = self._pick_worst_for_vacuum(stats)
            if vacuum_space:
                summary["vacuum"] = await self._timed(timings, f"vacuum({vacuum_space})", self._run_vacuum(vacuum_space))

            # --- Trigram pending lists: merge them off the write path (P1.2 T1) ---
            trgm_result = await self._timed(timings, "trgm_pending_clean", self._run_trgm_pending_clean(list(stats.keys())))
            if trgm_result:
                summary["trgm_pending_clean"] = trgm_result

            # --- Edge-table integrity (backfill worst-drifted space) ---
            edge_result = await self._timed(timings, "edge_integrity", self._run_edge_integrity(list(stats.keys())))
            if edge_result:
                summary["edge_integrity"] = edge_result

            # --- Edge types: re-mark spaces a SPARQL update dirtied ---
            reconcile_result = await self._timed(timings, "edge_type_reconcile", self._run_edge_type_reconcile(list(stats.keys())))
            if reconcile_result:
                summary["edge_type_reconcile"] = reconcile_result


            # --- Frame-slot integrity: report, then repair the worst ---
            #
            # Two steps because they answer different questions. The first
            # REPORTS drift and orphans for every space and repairs nothing —
            # an orphan is a row whose defining edge is gone, which a backfill
            # cannot fix because backfilling only ADDS. The second repairs the
            # single worst-drifted space with `backfill_frame_slot_table`, the
            # same shape as edge integrity above.
            fs_result = await self._timed(timings, "frame_slot_integrity", self._run_frame_slot_integrity(list(stats.keys())))
            if fs_result:
                summary["frame_slot_integrity"] = fs_result

            fs_fix = await self._timed(timings, "frame_slot_backfill", self._run_frame_slot_backfill(list(stats.keys())))
            if fs_fix:
                summary["frame_slot_backfill"] = fs_fix

            # --- Entity/slot sort integrity (derived from edge; issues/096) ---
            ess_result = await self._timed(timings, "entity_slot_sort_integrity", self._run_entity_slot_sort_integrity(list(stats.keys())))
            if ess_result:
                summary["entity_slot_sort_integrity"] = ess_result

            # --- Grouping self-link (entity-graph reads depend on it) ---
            selflink_result = await self._timed(timings, "grouping_self_link_check", self._run_grouping_self_link_check(list(stats.keys())))
            if selflink_result:
                summary["grouping_self_link"] = selflink_result

            # --- Graph registration (quads in a graph nothing lists; issues/116) ---
            graphreg_result = await self._timed(timings, "graph_registration_check", self._run_graph_registration_check(list(stats.keys())))
            if graphreg_result:
                summary["graph_registration"] = graphreg_result

            # --- Missing schema indexes (an interrupted bulk import; issues/156) ---
            index_result = await self._timed(timings, "space_index_check", self._run_space_index_check(list(stats.keys())))
            if index_result:
                summary["missing_indexes"] = index_result

            # --- Edge fan-out: refresh the traversal-amplification guard ---
            # Read on every query and it does change plans, so an empty or
            # stale table is a wrong plan. Nothing refreshed it periodically
            # before this: only an admin resync, an import, or the bulk loader.
            fanout_result = await self._timed(timings, "edge_fanout_refresh", self._run_edge_fanout_refresh(list(stats.keys())))
            if fanout_result:
                summary["edge_fanout_refresh"] = fanout_result

            # --- Type agreement: decide off the query path what it cannot ---
            # Self-gating: a space whose verdict still matches its token is
            # skipped for a catalog read, and one that proved unable to hold a
            # verdict is backed off. See `refresh_type_agreement`.
            agree_result = await self._timed(timings, "type_agreement_refresh", self._run_type_agreement_refresh(list(stats.keys())))
            if agree_result:
                summary["type_agreement"] = agree_result

            # --- Pattern verdicts: decide the implications the planner asked about ---
            # Only spaces with the write log; a full check each, never on the
            # query path (`pattern_verdict`).
            verdict_result = await self._timed(timings, "pattern_verdict_refresh", self._run_pattern_verdict_refresh(list(stats.keys())))
            if verdict_result:
                summary["pattern_verdicts"] = verdict_result

            # --- Stats: ONE recompute, replacing integrity + prune + rebuild ---
            stats_result = await self._timed(timings, "stats_recompute", self._run_stats_recompute(list(stats.keys())))
            if stats_result:
                summary["stats_recompute"] = stats_result

            # --- Value histograms (rebuild the worst-drifted space) ---
            vstats_result = await self._timed(timings, "value_stats_refresh", self._run_value_stats_refresh(list(stats.keys())))
            if vstats_result:
                summary["value_stats"] = vstats_result

            # --- Vector index REINDEX ---
            vector_result = await self._timed(timings, "vector_reindex", self._run_vector_reindex(list(stats.keys())))
            if vector_result:
                summary["vector_reindex"] = vector_result

            # --- Cleanup (once per day) ---
            if self._should_cleanup():
                summary["cleanup"] = await self._timed(timings, "cleanup", self._run_cleanup())

        except Exception as e:
            # One `except` covers the whole cycle, so a failure in ANY step
            # silently skips every step after it. The completion line below then
            # reports the untouched steps as None/False, which reads exactly
            # like a cycle that had nothing to do — which is how a per-cycle
            # InterfaceError went unnoticed. Record it so it cannot.
            summary["aborted"] = f"{type(e).__name__}: {e}"
            logger.error("MaintenanceJob cycle error: %s", e, exc_info=True)

        _cycle_parts.reset(parts_token)
        elapsed = (time.monotonic() - start) * 1000
        if summary["aborted"]:
            logger.error(
                "MaintenanceJob cycle ABORTED after %.0fms (%s) — analyze=%s "
                "vacuum=%s; every later step was SKIPPED, not clean; steps=%s spaces=%s",
                elapsed, summary["aborted"], summary["analyze"],
                summary["vacuum"], format_step_timings(timings),
                format_step_timings(parts),
            )
        else:
            logger.info(
                "MaintenanceJob cycle complete in %.0fms — analyze=%s vacuum=%s vector_reindex=%s cleanup=%s steps=%s spaces=%s",
                elapsed,
                summary["analyze"],
                summary["vacuum"],
                summary["vector_reindex"],
                summary["cleanup"],
                format_step_timings(timings),
                format_step_timings(parts),
            )
        return summary

    async def _timed(self, timings: Dict[str, float], name: str, coro):
        """Await *coro*, adding its wall time to ``timings[name]``.

        In a ``finally`` so a step that raises is still counted: the cycle's one
        ``except`` then reports the steps that ran, including the one that
        failed, which is the step an operator needs the time of.

        Waits for in-flight large writes first (`_yield_to_writes`). That wait
        is counted under ``yield_to_writes``, not the step's own time.
        """
        waited = await self._yield_to_writes(name)
        if waited:
            timings["yield_to_writes"] = timings.get("yield_to_writes", 0.0) + waited
        t = _step_clock()
        try:
            return await coro
        finally:
            timings[name] = timings.get(name, 0.0) + (_step_clock() - t)

    async def _yield_to_writes(self, before: str) -> float:
        """Wait while a large write is in flight. Returns the seconds waited.

        Write-performance plan P1.5. A large write's cost is cold index pages,
        and a full-space maintenance scan running beside it evicts more of
        them. The write announces itself with a shared advisory lock for the
        length of its transaction (`write_activity`); this counts the holders
        and polls until there are none, for at most `YIELD_MAX_WAIT_S`.

        Best effort, never raises: if the count itself fails, the step runs as
        it would have. A step that is already running is not paused.
        """
        if YIELD_MAX_WAIT_S <= 0:
            return 0.0
        from ..db.sparql_sql.write_activity import large_writes_in_flight
        t0 = time.monotonic()

        async def count() -> int:
            # A connection per poll, so a long wait holds none.
            async with self._pool.acquire() as conn:
                return await large_writes_in_flight(conn)
        try:
            n = await count()
            if not n:
                return 0.0
            first = n
            while n and time.monotonic() - t0 < YIELD_MAX_WAIT_S:
                await asyncio.sleep(YIELD_POLL_S)
                n = await count()
        except Exception as exc:
            logger.debug("MaintenanceJob: write-activity check failed before %s: %s",
                         before, exc)
            return 0.0
        waited = time.monotonic() - t0
        if n:
            logger.info(
                "MaintenanceJob: %d large write(s) still in flight after %.0fs; "
                "running %s anyway (VG_MAINTENANCE_YIELD_MAX_S)", n, waited, before)
        else:
            logger.info("MaintenanceJob: waited %.1fs for %d large write(s) "
                        "before %s", waited, first, before)
        return waited

    # ------------------------------------------------------------------
    # On-demand triggers (bypass freshness checks)
    # ------------------------------------------------------------------

    async def trigger_maintenance(self, space_id: str) -> Optional[Dict]:
        """Run the whole maintenance pass against ONE space.

        `ProcessScheduler.trigger_now` scopes a request by looking for
        `trigger_<process_type>` on the handler. There was no
        `trigger_maintenance`, so `process_type="maintenance"` with a `space_id`
        fell through to `run()` — the full sweep — and the parameter documented
        as "Target space (omit for auto-select)" was accepted and DISCARDED. A
        caller who scoped the request got no error and no scoping.

        Measured on a stack with 17 spaces:

            analyze     + space_id     0.16 s
            vacuum      + space_id     0.14 s
            maintenance + space_id     109 s     <- ignored the space entirely

        The 109 s is not the work for one space. `run()` scores every space and
        the six integrity phases each sweep all of them; that cost tracks the
        NUMBER OF SPACES, which is why it grows as fixtures are loaded and why
        `tests/api::test_trigger_maintenance` timed out here and not on a fresh
        stack.

        This runs the same phases in the same order, over `[space_id]` alone.
        It deliberately does NOT skip the freshness checks the way
        `trigger_analyze` does — "maintenance for this space" should mean what
        the tick would do for it, not more.
        """
        summary: Dict = {"space_id": space_id}
        try:
            summary["analyze"] = await self._run_analyze(space_id)
            summary["vacuum"] = await self._run_vacuum(space_id)
            one = [space_id]
            for key, phase in (
                ("edge_integrity", self._run_edge_integrity),
                ("edge_type_reconcile", self._run_edge_type_reconcile),
                # The step KEY keeps its spelling — a running deployment has
                # persisted and gated on it, so renaming it is a migration
                # rather than a rename. The function it calls acts on
                # `frame_slot` (`issues/183`).
                ("frame_entity_integrity", self._run_frame_slot_backfill),
                ("entity_slot_sort_integrity", self._run_entity_slot_sort_integrity),
                ("prop_sort_coverage", self._run_prop_sort_coverage),
                ("grouping_self_link", self._run_grouping_self_link_check),
                ("single_valued_integrity", self._run_single_valued_integrity),
                ("graph_registration", self._run_graph_registration_check),
                # Forced for the same reason as stats below: an explicit
                # trigger must not be declined by the per-space schedule.
                ("edge_fanout_refresh",
                 lambda ids: self._run_edge_fanout_refresh(ids, force=True)),
                # Forced: an explicit trigger must not be declined by the
                # per-space schedule (see `_run_stats_recompute`).
                ("stats_recompute",
                 lambda ids: self._run_stats_recompute(ids, force=True)),
                # Forced: the change gate would decline an unchanged space, and
                # an operator naming a space expects it to be re-measured.
                ("type_agreement",
                 lambda ids: self._run_type_agreement_refresh(ids, force=True)),
            ):
                try:
                    result = await phase(one)
                except Exception as exc:
                    # One phase failing must not hide the others, and the caller
                    # asked about a single space — say which phase, not just
                    # that "maintenance" failed.
                    logger.error("trigger_maintenance(%s): %s failed: %s",
                                 space_id, key, exc)
                    summary[key] = {"error": str(exc)[:200]}
                    continue
                if result:
                    summary[key] = result
        except Exception as exc:
            logger.error("trigger_maintenance(%s) failed: %s", space_id, exc)
            summary["error"] = str(exc)[:200]
        return summary

    async def trigger_analyze(self, space_id: str) -> Optional[Dict]:
        """Run ANALYZE on a specific space immediately."""
        return await self._run_analyze(space_id)

    async def trigger_vacuum(self, space_id: str) -> Optional[Dict]:
        """Run VACUUM on a specific space immediately."""
        return await self._run_vacuum(space_id)

    async def trigger_stats_rebuild(self, space_id: str) -> Optional[Dict]:
        """Run stats rebuild on a specific space immediately."""
        return await self._run_stats_rebuild(space_id)

    async def trigger_vector_reindex(self, space_id: str) -> Optional[Dict]:
        """Run vector index REINDEX on a specific space immediately (bypasses cooldown)."""
        return await self._run_vector_reindex([space_id], force=True)

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    async def _only_registered(self, stats: Dict[str, Dict]) -> Dict[str, Dict]:
        """Drop space-shaped tables that no live space owns, and any space this
        deployment has declared exempt."""
        registered = await self._registered_space_ids()
        if registered is None:
            return stats
        kept = {sid: v for sid, v in stats.items() if sid in registered}
        kept = self._drop_excluded(kept)
        dropped = len(stats) - len(kept)
        if dropped:
            logger.info("MaintenanceJob: ignoring %d space-shaped table group(s) "
                        "with no row in `space` (scored %d, maintaining %d)",
                        dropped, len(stats), len(kept))
        return kept

    def _drop_excluded(self, stats: Dict[str, Dict]) -> Dict[str, Dict]:
        """Remove spaces named in VG_MAINTENANCE_EXCLUDE_SPACES.

        `issues/112`, option 3. The benchmark fixtures are not spaces anyone
        serves, and maintaining them moves the ground the benchmarks stand on:
        a cycle re-ANALYZEd them mid-session and a bench read +91% worse with
        identical code, because the plan flipped on refreshed statistics.

        Configured per deployment rather than hardcoded, for two reasons. The
        fixture names are a property of a dev machine, not of the product, so
        a list of them does not belong in shipped code. And the exclusion is a
        real divergence from production — the maintenance job IS part of how a
        served space behaves — so it should be something a deployment opts
        into visibly, not a default that quietly makes benchmarks unlike
        production everywhere.

        Empty by default. Set it in the environment that runs benchmarks:

            VG_MAINTENANCE_EXCLUDE_SPACES=sp_lead_synth_100k,wordnet_frames

        IT ALSO WITHHOLDS THE SLOT-SORT COVERAGE MARKER, which is not obvious
        from the name and is the more expensive consequence (`issues/161`). The
        marker is written by this job's coverage probe, and `fast_slot_filter`
        declines without it — so an exempt space loses the FILTER fast path
        permanently, with no error and correct answers. Measured on
        `lead_nurture_100k`: ~20ms with the marker, >90s without, against a
        table that was complete and correct the whole time.

        An exempt space therefore needs
        `scripts/backfill_slot_sort_coverage.py` run against it whenever its
        data changes. The warning below fires only when the exemption is
        actually costing something.
        """
        if not self._excluded:
            return stats
        kept = {sid: v for sid, v in stats.items() if sid not in self._excluded}
        dropped = sorted(self._excluded & set(stats))
        if dropped:
            logger.info(
                "MaintenanceJob: skipping %d space(s) declared exempt via "
                "VG_MAINTENANCE_EXCLUDE_SPACES (%s). Their statistics and "
                "bloat are NOT maintained — see issues/112.",
                len(dropped), ", ".join(dropped))
            self._warn_exempt_lose_fast_path(dropped)
        return kept

    def _warn_exempt_lose_fast_path(self, dropped: List[str]) -> None:
        """Warn that exempt spaces keep a stale slot-sort marker (`issues/161`).

        ONCE PER SPACE per process. The condition is a configuration choice, not
        an event: it holds for every cycle until someone changes the environment,
        so repeating it each cycle would train operators to filter it out.

        NOT gated on the space actually having a slot-sort table. Checking would
        need a query, and this runs inside the cycle's bookkeeping where a
        failure would be noise at best; a plain RDF space that never had the
        fast path gets one harmless line naming a script that will report
        "no KG entity types" and change nothing.
        """
        if getattr(self, "_exempt_warned", None) is None:
            self._exempt_warned = set()
        fresh = [s for s in dropped if s not in self._exempt_warned]
        if not fresh:
            return
        self._exempt_warned.update(fresh)
        logger.warning(
            "MaintenanceJob: %d exempt space(s) (%s) will NOT have their "
            "entity_slot_sort coverage marker refreshed, so the FILTER fast "
            "path stays OFF for them — correct answers, orders of magnitude "
            "slower (issues/161). Run "
            "`scripts/backfill_slot_sort_coverage.py --space <id>` after any "
            "data change to those spaces.",
            len(fresh), ", ".join(fresh))

    async def _registered_space_ids(self):
        """The spaces that actually exist, per the `space` registry.

        Stats discovery pattern-matches `pg_stat_user_tables` for `%_rdf_quad`
        and `%_term`, which finds every table that LOOKS like a space —
        including orphans from dropped or half-created spaces. On this stack
        that is **58 scored against 17 registered**, and every integrity phase
        then sweeps all 58. The cost of a cycle tracked a number nobody manages.

        Spaces are explicitly created and dropped through the space manager, so
        the registry is the authority on which ones are live. Orphan TABLES are
        a separate problem with their own tool
        (`scripts/cleanup_orphan_space_tables.py`); this just stops maintaining
        them.

        Returns None when the registry cannot be read — the caller then keeps
        every space rather than silently maintaining nothing, because "the
        registry is unavailable" and "there are no spaces" must not look alike.
        """
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch("SELECT space_id FROM space")
            return {r["space_id"] for r in rows}
        except Exception as exc:
            logger.warning("MaintenanceJob: cannot read the space registry (%s); "
                           "scoring every space-shaped table this cycle", exc)
            return None

    async def _fetch_space_stats(self) -> Dict[str, Dict]:
        """Query pg_stat_user_tables for space tables, grouped by space_id.

        If a psycopg config is available the query runs in a background thread
        so it never blocks the event loop.

        Returns:
            {space_id: {n_mod_since_analyze, last_analyze, n_dead_tup, last_vacuum, ...}}
        """
        if self._pg_config:
            stats = await asyncio.to_thread(self._sync_fetch_space_stats)
            return await self._only_registered(stats)

        # Fallback: use the asyncpg pool directly
        return await self._only_registered(await self._async_fetch_space_stats())

    async def _async_fetch_space_stats(self) -> Dict[str, Dict]:
        """asyncpg-based stats fetch (original implementation)."""
        query = """
            SELECT
                relname,
                n_dead_tup,
                n_live_tup,
                n_mod_since_analyze,
                last_analyze,
                last_autoanalyze,
                last_vacuum,
                last_autovacuum
            FROM pg_stat_user_tables
            WHERE relname LIKE '%\\_rdf\\_quad' OR relname LIKE '%\\_term'
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(query)
        return self._aggregate_space_stats(rows)

    def _sync_fetch_space_stats(self) -> Dict[str, Dict]:
        """Thread-safe stats fetch using a dedicated psycopg connection."""
        import psycopg
        import psycopg.rows
        conn = self._make_sync_connection()
        try:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("""
                    SELECT
                        relname,
                        n_dead_tup,
                        n_live_tup,
                        n_mod_since_analyze,
                        last_analyze,
                        last_autoanalyze,
                        last_vacuum,
                        last_autovacuum
                    FROM pg_stat_user_tables
                    WHERE relname LIKE '%\\_rdf\\_quad' OR relname LIKE '%\\_term'
                """)
                rows = cur.fetchall()
        finally:
            conn.close()
        return self._aggregate_space_stats(rows)

    @staticmethod
    def _aggregate_space_stats(rows) -> Dict[str, Dict]:
        """Aggregate per-table pg_stat rows into per-space summaries."""
        spaces: Dict[str, Dict] = {}
        for row in rows:
            relname = row["relname"]
            if relname.endswith("_rdf_quad"):
                sid = space_id_for_prefix(relname[: -len("_rdf_quad")])
            elif relname.endswith("_term"):
                sid = space_id_for_prefix(relname[: -len("_term")])
            else:
                continue

            if sid not in spaces:
                spaces[sid] = {
                    "n_live_tup": 0,
                    "n_mod_since_analyze": 0,
                    "last_analyze": None,
                    "n_dead_tup": 0,
                    "last_vacuum": None,
                }

            entry = spaces[sid]
            entry["n_live_tup"] += _live_rows(row)
            entry["n_mod_since_analyze"] += row["n_mod_since_analyze"] or 0
            entry["n_dead_tup"] += row["n_dead_tup"] or 0

            # The LATER of the two, not "manual if present". `or` returned the
            # manual timestamp whenever it was non-NULL, so a table autovacuumed
            # or autoanalyzed perfectly well but last touched by hand weeks ago
            # read as weeks stale forever — and kept being re-picked.
            last_a = _latest(row["last_analyze"], row["last_autoanalyze"])
            if last_a is not None:
                if entry["last_analyze"] is None or last_a < entry["last_analyze"]:
                    entry["last_analyze"] = last_a

            last_v = _latest(row["last_vacuum"], row["last_autovacuum"])
            if last_v is not None:
                if entry["last_vacuum"] is None or last_v < entry["last_vacuum"]:
                    entry["last_vacuum"] = last_v

        return spaces

    def _pick_worst_for_analyze(self, stats: Dict[str, Dict]) -> Optional[str]:
        """Pick the space most in need of ANALYZE, or None if all are fresh."""
        now = datetime.now(timezone.utc)
        best_space = None
        best_score = -1.0

        for sid, s in stats.items():
            mods = s["n_mod_since_analyze"]
            last = s["last_analyze"]
            minutes_since = (
                (now - last).total_seconds() / 60.0 if last else float("inf")
            )

            # NEED IS NECESSARY, NOT MERELY SUFFICIENT (`issues/236`).
            #
            # This was `mods < THRESHOLD and minutes_since < STALENESS`, a
            # CONJUNCTION — so once the staleness window passed, elapsed time
            # alone made a space eligible and the score below then ranked it by
            # the very staleness that let it in. Nothing re-checked whether
            # there was work. Measured on production: three FIXTURE spaces with
            # zero pending mods and zero dead tuples had absorbed 32,115
            # ANALYZEs and 13,696 VACUUMs, and `<space>_rdf_quad` — 24 GB,
            # `n_mod_since_analyze = 0` — was being ANALYZEd every ~25 minutes
            # at 24.8s a pass.
            #
            # Staleness keeps its job: it ORDERS the queue, inside the score. It
            # no longer POPULATES it.
            #
            # `last is None` stays eligible — a never-analyzed space must get its
            # first pass, which is what the `inf` branch below was protecting.
            if mods < analyze_floor(s.get("n_live_tup", 0)) and last is not None:
                continue

            # Score: mods weighted by staleness.  A space reaching here with
            # mods == 0 has never been analyzed, so staleness alone orders it.
            if mods == 0:
                score = minutes_since   # inf when never analyzed
            else:
                score = mods * (1.0 + minutes_since / 60.0)
            if score > best_score:
                best_score = score
                best_space = sid

        if best_space:
            logger.info("MaintenanceJob: ANALYZE pick → %s (score=%.1f)", best_space, best_score)
        else:
            logger.info("MaintenanceJob: all spaces fresh for ANALYZE, skipping")
        return best_space

    def _pick_worst_for_vacuum(self, stats: Dict[str, Dict]) -> Optional[str]:
        """Pick the space most in need of VACUUM, or None if all are fresh."""
        now = datetime.now(timezone.utc)
        best_space = None
        best_score = -1.0

        for sid, s in stats.items():
            dead = s["n_dead_tup"]
            last = s["last_vacuum"]
            minutes_since = (
                (now - last).total_seconds() / 60.0 if last else float("inf")
            )

            # NEED IS NECESSARY (`issues/236`) — see `_pick_worst_for_analyze`.
            # The VACUUM half of the same conjunction, and the more obviously
            # wrong of the two: `<space>_term` is INSERT-ONLY — lifetime
            # `n_tup_upd = 0`, six deletes, zero dead tuples — and had been
            # vacuumed 9,543 times for 26.9 hours, entirely on elapsed time.
            if dead < vacuum_floor(s.get("n_live_tup", 0)) and last is not None:
                continue

            # Score: dead tuples weighted by staleness.  A space reaching here
            # with dead == 0 has never been vacuumed, so staleness alone orders it.
            if dead == 0:
                score = minutes_since   # inf when never vacuumed
            else:
                score = dead * (1.0 + minutes_since / 60.0)
            if score > best_score:
                best_score = score
                best_space = sid

        if best_space:
            logger.info("MaintenanceJob: VACUUM pick → %s (score=%.1f)", best_space, best_score)
        else:
            logger.info("MaintenanceJob: all spaces fresh for VACUUM, skipping")
        return best_space

    # ------------------------------------------------------------------
    # Execution helpers
    # ------------------------------------------------------------------

    async def _run_analyze(self, space_id: str) -> Dict:
        """Run ANALYZE on space tables.

        When *postgresql_config* is available, the work runs in a background
        thread via a dedicated psycopg connection (autocommit=True) so the
        event loop is never blocked.
        """
        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "analyze", process_subtype=space_id, instance_id=self._instance_id, status="running"
            )
            await self._tracker.mark_running(process_id, self._instance_id)

        # Only the tables that actually have work (`issues/236`).
        tables = await self._tables_needing("ANALYZE", space_id)
        try:
            if not tables:
                result = {"space_id": space_id, "tables_analyzed": 0,
                          "tables_attempted": 0, "skipped": "no table needed it"}
                if self._tracker and process_id:
                    await self._tracker.mark_completed(process_id, result_details=result)
                logger.info("MaintenanceJob: ANALYZE %s — no table needed it", space_id)
                return result

            if self._pg_config:
                analyzed = await asyncio.to_thread(self._sync_run_tables, "ANALYZE", tables)
            else:
                analyzed = await self._async_run_tables("ANALYZE", tables)

            attempted = len(tables)
            result = {"space_id": space_id, "tables_analyzed": analyzed,
                      "tables_attempted": attempted}
            if self._tracker and process_id:
                await self._tracker.mark_completed(process_id, result_details=result)
            _log_table_op_outcome("ANALYZE", space_id, analyzed, attempted)
            return result

        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("ANALYZE failed for space %s: %s", space_id, e)
            return {"space_id": space_id, "error": str(e)}

    async def _run_vacuum(self, space_id: str) -> Dict:
        """Run VACUUM on space tables.

        When *postgresql_config* is available, the work runs in a background
        thread via a dedicated psycopg connection (autocommit=True) so the
        event loop is never blocked.
        """
        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "vacuum", process_subtype=space_id, instance_id=self._instance_id, status="running"
            )
            await self._tracker.mark_running(process_id, self._instance_id)

        # Only the tables that actually have work (`issues/236`).
        tables = await self._tables_needing("VACUUM", space_id)
        try:
            if not tables:
                result = {"space_id": space_id, "tables_vacuumed": 0,
                          "tables_attempted": 0, "skipped": "no table needed it"}
                if self._tracker and process_id:
                    await self._tracker.mark_completed(process_id, result_details=result)
                logger.info("MaintenanceJob: VACUUM %s — no table needed it", space_id)
                return result

            if self._pg_config:
                vacuumed = await asyncio.to_thread(self._sync_run_tables, "VACUUM", tables)
            else:
                vacuumed = await self._async_run_tables("VACUUM", tables)

            attempted = len(tables)
            result = {"space_id": space_id, "tables_vacuumed": vacuumed,
                      "tables_attempted": attempted}
            if self._tracker and process_id:
                await self._tracker.mark_completed(process_id, result_details=result)
            _log_table_op_outcome("VACUUM", space_id, vacuumed, attempted)
            return result

        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("VACUUM failed for space %s: %s", space_id, e)
            return {"space_id": space_id, "error": str(e)}

    async def _run_single_valued_integrity(self, space_ids: List[str]) -> Optional[Dict]:
        """Subjects holding two values where the KG layer allows one. `issues/175`.

        WHY A PROBE AND NOT A CONSTRAINT. The obvious fix — a partial unique
        index per predicate — was proposed and withdrawn. VitalGraph is a general
        quad store: any predicate may be single- or multi-valued for any subject
        at any time, and `multiple_values` on a VitalSigns property describes what
        a MODEL expects of the objects it manages, not a contract the store makes
        about every quad written through it. Worse, every quad insert uses a
        targetless `ON CONFLICT DO NOTHING`, which applies to every unique index
        on the table — so such an index would not reject legitimate multi-valued
        RDF, it would silently discard it. Detection reports; a constraint would
        have deleted.

        THE SCOPING RULE, and both halves are needed. A duplicate is a defect
        when the subject's `vitaltype` is a class the KG layer manages AND the
        predicate is `multiple_values=False`. Neither alone works: on the
        production space every violating subject carried a KG vitaltype, which
        makes condition 1 look sufficient until `MultiChoiceSlot`, equally
        KG-managed, whose 96 duplicated values are entirely correct. And
        predicate cardinality alone would flag ordinary RDF loaded into the same
        space, which the KG layer does not govern.

        COST, measured: 64s for 22 predicates on a 46.6M-quad space. That is in
        line with what this job already spends — `entity_slot_sort_drift` is
        97-133s on a comparable space — and it is gated by `should_run_watch`, so
        it runs hourly per space rather than every cycle.

        This is a check on the write-path locks (`issues/173`, `issues/174`), not
        a substitute for them. Serialised writers cannot produce this; the probe
        exists because every confident "that path is covered" in those issues was
        wrong at least once, and because imports, restores and manual SQL
        introduce duplicates with no concurrency involved at all.
        """
        from ..db.sparql_sql.update_lock import HAS_KG_GRAPH_URI  # noqa: F401

        findings: List[Dict] = []
        for space_id in space_ids:
            if not should_run_watch("single_valued_integrity", space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    preds = await self._single_valued_predicates(conn, space_id)
                    if not preds:
                        continue
                    async with maintenance_timeouts(conn):
                        for uri, p_uuid in preds:
                            # Per predicate, so one slow aggregate skips itself
                            # rather than ending the probe for the whole space.
                            # The client timeout is not optional here: asyncpg
                            # abandons a statement at command_timeout regardless
                            # of any server-side SET, and this phase measured
                            # 116s across 22 predicates.
                            # Grouped by (subject, context): the same subject may
                            # legitimately hold different values in different
                            # graphs, and collapsing them would invent defects.
                            # AGGREGATE FIRST, then check the type. The
                            # obvious shape puts the vitaltype EXISTS inside the
                            # scan, which evaluates it per row — millions of
                            # times — and does not finish. Duplicates are rare by
                            # construction, so grouping first leaves a handful of
                            # subjects for the type check to look at.
                            try:
                                n = await conn.fetchval(f"""
                                    SELECT count(*) FROM (
                                        SELECT subject_uuid, context_uuid
                                          FROM {space_prefix(space_id)}_rdf_quad
                                         WHERE predicate_uuid = $1
                                         GROUP BY 1, 2 HAVING count(*) > 1) d
                                     WHERE EXISTS (
                                         SELECT 1 FROM {space_prefix(space_id)}_rdf_quad vt
                                          WHERE vt.subject_uuid = d.subject_uuid
                                            AND vt.predicate_uuid = $2)
                                """, p_uuid, self._vitaltype_uuid(space_id),
                                    timeout=PROBE_CLIENT_TIMEOUT_S)
                            except (asyncio.TimeoutError, asyncpg.QueryCanceledError):
                                logger.info(
                                    "single-valued integrity: %s timed out on %s;"
                                    " the other predicates still ran", space_id,
                                    uri.rsplit("#", 1)[-1])
                                continue
                            if n:
                                findings.append({"space_id": space_id,
                                                 "predicate": uri, "subjects": n})
            except asyncpg.UndefinedTableError:
                continue          # not a KG space
            except Exception as exc:
                log_probe_failure("single_valued_integrity", space_id, exc)
                continue

        for f in findings:
            # ERROR, not WARNING: a single-valued property holding two values is
            # a write that should have been serialised and was not, and one such
            # subject returned an EMPTY PAGE from the entity listing rather than
            # a wrong one — silent, and only found because a customer saw it.
            logger.error(
                "single-valued integrity: %s has %d subject(s) holding more than "
                "one %s. The KG layer treats this property as single-valued, so "
                "these are write races or imported damage, not data. Repair with "
                "scripts/repair_duplicate_single_valued.py (issues/175).",
                f["space_id"], f["subjects"], f["predicate"].rsplit("#", 1)[-1])
        return {"violations": findings} if findings else None

    def _vitaltype_uuid(self, space_id: str):
        from ..db.sparql_sql.sparql_sql_space_impl import _generate_term_uuid
        return _generate_term_uuid(
            "http://vital.ai/ontology/vital-core#vitaltype", "U")

    async def _single_valued_predicates(self, conn, space_id: str):
        """(uri, uuid) for predicates IN USE here that the ontology calls single.

        Derived, never listed. A hand-picked set covered 5 of the 22 single-valued
        predicates actually present on the production space and missed both that
        were corrupted — the guarantee then applies to whatever someone last
        remembered to add, which is the silent-absence failure these issues keep
        finding. `{space}_rdf_pred_stats` gives what is in use for one small scan.

        Unknown to the ontology is NOT treated as single-valued: `rdf:type` is
        exactly that case and a resource may legitimately carry several types.
        """
        try:
            rows = await conn.fetch(
                f"SELECT s.predicate_uuid, t.term_text"
                f"  FROM {space_prefix(space_id)}_rdf_pred_stats s"
                f"  JOIN {space_prefix(space_id)}_term t ON t.term_uuid = s.predicate_uuid")
        except Exception:
            return []
        out = []
        for r in rows:
            uri = r["term_text"]
            if _cardinality_is_single(uri):
                out.append((uri, r["predicate_uuid"]))
        return out


    async def _run_grouping_self_link_check(self, space_ids: List[str]) -> Optional[Dict]:
        """Report grouping URIs that are not members of their own graph.

        Every object in an entity's graph carries `hasKGGraphURI -> <entity>`,
        the entity included. The retrieval queries now rely on that: they select
        the graph in ONE branch by grouping URI, where they used to UNION in a
        second branch that re-fetched the entity by pinning its URI.

        That second branch was compensation, and it hid the breakage completely
        — 619 targets across 12 spaces had no self-link and nothing surfaced,
        because the branch supplied the entity's own properties anyway. With the
        compensation gone a missing self-link means the entity's name, type and
        status silently vanish from its graph while the object count still looks
        plausible. So the invariant has to be watched rather than assumed.

        REPORTS, does not repair. Writing the quad is a data change on a path
        that never wrote quads before, and the repair already exists as
        `scripts/repair_grouping_self_link.py` where it can be reviewed before
        it runs.
        """
        GRAPH_URI_PRED = "http://vital.ai/ontology/haley-ai-kg#hasKGGraphURI"
        # DELIBERATELY NOT under `maintenance_timeouts`, unlike the repairs.
        #
        # This is a WATCH: it writes nothing and only logs. Giving it the
        # 15-minute maintenance budget would let it run LONGER, and it is one of
        # the two things `issues/143` measured burning the box -- 38.6s per pass,
        # ~35s/cycle across spaces, sequential-scanning the quad table and
        # evicting the buffer cache the read path depends on. The read fence is
        # the right ceiling for it: if it cannot answer in 60s, the honest
        # outcome is to give up and say so, not to keep scanning.
        #
        # The same reasoning covers `_run_graph_registration_check`.
        for space_id in space_ids:
            if not should_run_watch("grouping_self_link", space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    pred = await conn.fetchval(
                        f"SELECT term_uuid FROM {space_prefix(space_id)}_term WHERE term_text = $1",
                        GRAPH_URI_PRED)
                    if not pred:
                        continue
                    broken = await conn.fetchval(f"""
                        WITH targets AS (
                            SELECT DISTINCT object_uuid AS e, context_uuid AS ctx
                            FROM {space_prefix(space_id)}_rdf_quad WHERE predicate_uuid = $1)
                        SELECT count(*) FROM targets t WHERE NOT EXISTS (
                            SELECT 1 FROM {space_prefix(space_id)}_rdf_quad q
                            WHERE q.predicate_uuid = $1 AND q.subject_uuid = t.e
                              AND q.object_uuid = t.e AND q.context_uuid = t.ctx)
                    """, pred)
                    # A grouping target with NO type is the other way a
                    # grouping graph comes back empty. The self-link may be
                    # present, but a typeless subject builds no GraphObject, so
                    # the entity is absent from its own graph and the read
                    # returns nothing. Observed once on a 5.1M-quad space: a
                    # campaign URI carrying only the three server properties,
                    # with 26 objects grouped under it. Neither the import-time
                    # stamping nor either SQL backfill can create that — all
                    # three require rdf:type = KGEntity — so the origin is
                    # unexplained, which is precisely why it is worth watching
                    # rather than assuming it cannot happen again.
                    typeless = await conn.fetchval(f"""
                        WITH targets AS (
                            SELECT DISTINCT object_uuid AS e
                            FROM {space_prefix(space_id)}_rdf_quad WHERE predicate_uuid = $1)
                        SELECT count(*) FROM targets t WHERE NOT EXISTS (
                            SELECT 1 FROM {space_prefix(space_id)}_rdf_quad q
                            JOIN {space_prefix(space_id)}_term p ON p.term_uuid = q.predicate_uuid
                            WHERE q.subject_uuid = t.e
                              AND p.term_text IN (
                                'http://www.w3.org/1999/02/22-rdf-syntax-ns#type',
                                'http://vital.ai/ontology/vital-core#vitaltype'))
                    """, pred)
                    if not broken and not typeless:
                        continue
                    if broken:
                        logger.warning(
                            "Grouping self-link: %s has %d URI(s) that group "
                            "objects but are not members of their own graph — "
                            "those ROOTS lose their own properties from "
                            "graph reads. A root is not necessarily an entity: "
                            "hasKGGraphURI also groups document graphs, and "
                            "KGDocument roots carry the self-link for the same "
                            "reason (see _set_document_grouping_uris). Run "
                            "scripts/repair_grouping_self_link.py --space %s",
                            space_id, broken, space_id)
                    if typeless:
                        logger.warning(
                            "Grouping target without a type: %s has %d URI(s) "
                            "that group objects but carry no rdf:type or "
                            "vitaltype. Their graphs read as EMPTY, "
                            "because a typeless subject builds no object. "
                            "Decide whether the URI should be typed or whether "
                            "its members are grouped under the wrong URI.",
                            space_id, typeless)
                    return {"space_id": space_id, "missing_self_links": broken,
                            "typeless_targets": typeless}
            except Exception as exc:
                logger.debug("Self-link check skipped for %s: %s", space_id, exc)
                continue
        return None

    async def _run_graph_registration_check(self, space_ids: List[str]) -> Optional[Dict]:
        """Report quads sitting in a graph the `graph` catalog does not list.

        `issues/116`. Registration is implicit on three impl functions —
        `add_rdf_quad`, `add_rdf_quads_batch`, `add_rdf_quads_batch_bulk`, all
        of which call `_ensure_graphs_registered` — rather than on the act of
        landing quads. Any path that writes another way skips it silently, and
        the data is then queryable by naming the URI while everything that
        LISTS graphs sees nothing.

        Two writers did exactly that, found one at a time and months apart:
        `scripts/load_wordnet_csv.py` left three fixtures holding 31M quads
        with no catalog row, and `bulk_export.import_space` copied whole spaces
        in and registered nothing. Both are fixed. Nothing stops a third, which
        is what this watches for — it is one query, and it would have caught
        both.

        REPORTS, does not repair, on the same principle as the self-link check
        above and for a sharper reason: registering from a sweep fixes the
        symptom on a schedule and leaves every writer free to keep skipping it.
        `register_graphs_from_data` is the repair, callable where it can be
        reviewed before it runs.
        """
        from ..db.sparql_sql.graph_registry import distinct_contexts_from
        for space_id in space_ids:
            if not should_run_watch("graph_registration", space_id):
                continue
            await self._yield_to_writes(f"graph_registration_check({space_id})")
            try:
                async with self._pool.acquire() as conn:
                    # One index descent per graph, not a read of every quad:
                    # the full DISTINCT was one of the three scans running
                    # during the slow large writes (write plan P1.5).
                    contexts = await distinct_contexts_from(
                        conn, space_id, f"{space_prefix(space_id)}_rdf_quad")
                    rows = await conn.fetch(
                        f"""
                        SELECT t.term_text
                        FROM ({contexts}) c
                        JOIN {space_prefix(space_id)}_term t ON t.term_uuid = c.context_uuid
                        WHERE t.term_text <> $2
                          AND NOT EXISTS (
                            SELECT 1 FROM graph g
                            WHERE g.space_id = $1 AND g.graph_uri = t.term_text)
                        LIMIT 20
                        """, space_id, DEFAULT_GRAPH_URI)
                if not rows:
                    continue
                unlisted = [r["term_text"] for r in rows]
                logger.warning(
                    "Unregistered graph: %s holds quads in %d graph(s) the "
                    "catalog does not list (%s). The data is queryable by URI "
                    "but invisible to anything that lists graphs — some writer "
                    "landed quads without registering. See issues/116; repair "
                    "with graph_registry.register_graphs_from_data.",
                    space_id, len(unlisted), ", ".join(unlisted[:5]))
                return {"space_id": space_id, "unlisted_graphs": unlisted}
            except Exception as exc:
                # A space with no quad table yet, or mid-creation. Not a finding.
                logger.debug("Graph registration check skipped for %s: %s",
                             space_id, exc)
                continue
        return None

    async def _run_trgm_pending_clean(self, space_ids: List[str]) -> Optional[Dict]:
        """Merge each space's trigram pending list. Returns `{space: pages}` cleaned.

        Write-performance plan P1.2 T1 (`trgm_pending`). The trigram index's
        pending list is merged by whichever INSERT crosses its limit; that cost
        ~1.0 s on four large writes in five at the server's 4 MB default. With a
        larger per-index limit the list is merged HERE instead, every cycle, at a
        cost nearly flat in how much is pending (cold: 1.1 s for one write's
        entries, 1.6 s for sixteen).

        Every cycle, not change-gated: an empty list is a metapage read. Runs
        after `_yield_to_writes` like every step, so it does not compete with a
        large write for cold pages. A space whose index still has the server
        default is reported once per process; the merge still runs there.
        """
        from ..db.sparql_sql.trgm_pending import (
            LIMIT_KB, clean_pending_list, index_is_literal_only, pending_limit_kb)
        cleaned: Dict[str, int] = {}
        reported = self.__dict__.setdefault("_trgm_limit_reported", set())
        scope_reported = self.__dict__.setdefault("_trgm_scope_reported", set())
        for space_id in space_ids:
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        t0 = time.monotonic()
                        pages = await clean_pending_list(conn, space_id)
                        took = time.monotonic() - t0
                        if (LIMIT_KB > 0 and pages is not None
                                and space_id not in reported
                                and await pending_limit_kb(conn, space_id) is None):
                            reported.add(space_id)
                            logger.warning(
                                "Space %s: its trigram index has no "
                                "gin_pending_list_limit, so large writes still "
                                "merge the pending list themselves (~1 s each, cold). "
                                "Set it with `python scripts/"
                                "migrate_trgm_pending_list_limit.py --space %s "
                                "--apply`.", space_id, space_id)
                        if (pages is not None and space_id not in scope_reported
                                and await index_is_literal_only(conn, space_id) is False):
                            scope_reported.add(space_id)
                            logger.warning(
                                "Space %s: its trigram index still covers every "
                                "term, URIs included (~50x the literal text it "
                                "serves, and a trigram write for every new URI). "
                                "Rebuild it literal-only with `python scripts/"
                                "migrate_trgm_literal_only.py --apply` "
                                "(issues/383).", space_id)
            except Exception as exc:
                log_probe_failure("trgm_pending_clean", space_id, exc)
                continue
            if pages:
                cleaned[space_id] = pages
                logger.info("MaintenanceJob: trigram pending list of %s: "
                            "%d page(s) merged in %.0f ms", space_id, pages, took * 1000)
        return cleaned or None

    async def _run_space_index_check(self, space_ids: List[str]) -> Optional[Dict]:
        """Report spaces missing indexes the schema names. DETECTION ONLY.

        `issues/156`: a bulk import interrupted between dropping its indexes and
        recreating them leaves a space on primary keys only — every answer
        correct, every query a scan, nothing reporting it. One catalog query per
        space, compared with `create_space_indexes_sql`, turns that into a
        WARNING for every cause, including ones nobody has thought of.

        It does NOT repair: a non-concurrent `CREATE INDEX` on a large table
        blocks its writes for minutes, which is an operator's decision. An
        import still running legitimately has its indexes dropped, so the
        message names that possibility before the repair.
        """
        from ..db.sparql_sql.space_indexes import (
            invalid_space_indexes, missing_space_indexes)
        findings: Dict[str, List[str]] = {}
        for space_id in space_ids:
            if not should_run_watch("space_indexes", space_id,
                                    interval_s=SPACE_INDEX_CHECK_INTERVAL_S):
                continue
            try:
                async with self._pool.acquire() as conn:
                    missing = await missing_space_indexes(conn, space_id)
                    invalid = (await invalid_space_indexes(conn, space_id)
                               if missing else [])
            except Exception as exc:
                log_probe_failure("space_index_check", space_id, exc)
                continue
            if invalid:
                # Its own message (`issues/272`): the cause and the repair
                # differ from an absent index. A cancelled CONCURRENTLY build
                # left it; the planner ignores it and writes still maintain it.
                logger.warning(
                    "Space %s has %d INVALID schema index(es) (%s): present in "
                    "the catalog, never used by the planner, still maintained on "
                    "every write — left by a failed or cancelled CREATE/REINDEX "
                    "CONCURRENTLY. Repair: DROP INDEX CONCURRENTLY, then recreate "
                    "it (issues/272).", space_id, len(invalid), ", ".join(invalid[:6]))
            missing = [(n, t) for n, t in missing if n not in set(invalid)]
            if invalid or missing:
                findings[space_id] = [name for name, _ in missing] + list(invalid)
            if missing:
                logger.warning(
                    "Space %s is MISSING %d schema index(es) (%s%s). Queries stay "
                    "correct but scan; if no bulk import is running on it right "
                    "now, repair with `python scripts/ensure_space_indexes.py "
                    "--space %s` (issues/156).",
                    space_id, len(missing), ", ".join(n for n, _ in missing[:6]),
                    ", ..." if len(missing) > 6 else "", space_id)
        return {"spaces": findings} if findings else None

    async def _run_edge_fanout_refresh(self, space_ids: List[str],
                                       force: bool = False) -> Optional[Dict]:
        """Recompute `{space}_edge_fanout` when it is EMPTY or its slot is due.

        The table is read on every query — `generator.py` loads it and
        `emit_slice` asks `assess_traversal` whether a two-phase probe's
        traversal amplifies — and it DOES change plans: measured across the
        whole query tier, 61 consultations, 2 declines ("hop tail 468 exceeds
        16 — this direction fans out"). So a stale or absent value is a wrong
        plan, not a missed optimisation.

        TWO GATES, IN COST ORDER, and the first is the one that matters.

        EMPTY IS NOT SAFE, it is SILENT. `emit_slice` guards its use with
        `if fanout:`, so a space whose table has no rows skips the check
        entirely and gets no protection and no warning — absence reads as
        "nothing amplifies" when it means "nobody measured". Found on
        `sp_lead_synth_100k`, which has zero rows while every graph fixture has
        8-10. That case is repaired whenever it is seen, regardless of schedule.

        Otherwise SCHEDULE-GATED, per space and phase-offset, like
        `_run_stats_recompute`. Not change-gated: the cheap change probes count
        ROWS, and fan-out can shift without the row count moving — rewiring the
        same number of edges onto one hub changes the distribution and nothing
        else. A row-count gate would miss exactly the change that matters.
        """
        if not self._pool:
            return None
        from vitalgraph.db.sparql_sql.sync_edge_fanout import compute_edge_fanout

        refreshed, repaired, failed = {}, [], []
        for sid in space_ids:
            try:
                async with self._pool.acquire() as conn:
                    try:
                        empty = not await conn.fetchval(
                            f"SELECT 1 FROM {space_prefix(sid)}_edge_fanout LIMIT 1")
                        # Only asked when the table is EMPTY, and that ordering
                        # is not cosmetic. `edge_type_uuid` need not be indexed,
                        # so on a space whose edges are ALL untyped this stops
                        # only at the end of the table — a full scan, per space,
                        # per cycle, to answer a question that does not arise
                        # unless there are no rows to begin with.
                        #
                        # A space with no TYPED edges has no fan-out to record
                        # and zero rows is the right answer, so flagging it
                        # would queue a rebuild that can never converge.
                        has_edges = bool(empty) and bool(await conn.fetchval(
                            f"SELECT 1 FROM {space_prefix(sid)}_edge "
                            f"WHERE edge_type_uuid IS NOT NULL LIMIT 1"))
                    except asyncpg.UndefinedTableError:
                        continue            # no edge/fanout table (non-KG space)
                    except asyncpg.UndefinedColumnError:
                        continue            # predates edge_type_uuid

                    if empty and has_edges:
                        reason = "empty"
                    elif force or edge_fanout_due(sid):
                        reason = "due"
                    else:
                        continue

                    async with conn.transaction():
                        rows = await compute_edge_fanout(conn, sid)
                    mark_edge_fanout_done(sid)
                    refreshed[sid] = rows
                    if reason == "empty":
                        repaired.append(sid)
                        logger.warning(
                            "edge_fanout: %s had NO rows while carrying typed "
                            "edges, so the traversal-amplification guard was "
                            "skipped for every query. Rebuilt %d bucket(s).",
                            sid, rows)
            except Exception as exc:
                failed.append(sid)
                log_probe_failure("edge_fanout_refresh", sid, exc)

        if not refreshed and not failed:
            return None
        out: Dict = {"refreshed": refreshed}
        if repaired:
            out["repaired_empty"] = repaired
        if failed:
            out["failed"] = failed
        return out

    async def _run_edge_type_reconcile(self, space_ids: List[str]) -> Optional[Dict]:
        """Re-mark the spaces whose edge types a SPARQL update dirtied (`issues/293`).

        A query reads an edge's vitaltype off `edge.edge_type_uuid` only in a
        MARKED space (`sync_edge_table`). An update that may change an edge's
        vitaltype unmarks its space in its own transaction, because its edge
        sync runs after it. This reconciles the column against the quads and
        marks the space again, unless it was dirtied meanwhile (next cycle).

        Only spaces with a marker row whose counters differ, which is to say
        only after such an update: one indexed read otherwise. A space never
        marked has no row until an update dirties it, and is otherwise left to
        `scripts/migrate_edge_types_maintained.py`.
        """
        if not self._pool:
            return None
        from ..db.sparql_sql.sync_edge_table import EDGE_TYPES_TABLE, reconcile_edge_types
        try:
            async with self._pool.acquire() as conn:
                if await conn.fetchval("SELECT to_regclass($1)", EDGE_TYPES_TABLE) is None:
                    return None
                dirty = [r["space_id"] for r in await conn.fetch(
                    f"SELECT space_id FROM {EDGE_TYPES_TABLE} "
                    f"WHERE dirty_gen <> clean_gen AND space_id = ANY($1::text[])",
                    list(space_ids))]
        except Exception as exc:
            logger.warning("edge type reconcile: could not read markers: %s", exc)
            return None
        out = {}
        for sid in dirty:
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        out[sid] = await reconcile_edge_types(
                            conn, sid, timeout=PROBE_CLIENT_TIMEOUT_S)
            except Exception as exc:
                # Left dirty: queries keep the quad checks, and the next cycle
                # tries again.
                logger.warning("edge type reconcile for %s failed: %s", sid, exc)
        return out or None

    async def _run_type_agreement_refresh(self, space_ids: List[str],
                                          force: bool = False) -> Optional[Dict]:
        """Decide whether `rdf:type` can be read off the derived type columns.

        THE QUESTION IS EXPENSIVE AND THE ANSWER IS CHEAP TO KEEP, which is the
        whole reason it belongs here. `edge_type_agreement` used to ask it on
        the query path under a 250 ms budget; measured on production the frame
        form needs **122,488 ms**, scanning 3,007,724 mirror rows against
        7,143,296 type quads. So it always timed out, the optimisation never
        fired, and every query paid the budget plus a `count(*)` over millions
        of rows to re-derive the same "I don't know" — 111 s of generation
        time in a 43-minute window, and 11.4 hours of cumulative database time
        across all spaces.

        Here there is no user waiting, so the question is simply answered. What
        it is worth: `issues/182` measured the edge type constraint at 6.8x of
        the reference CONSTRUCT's cost, and the frame one at 1.5x.

        SELF-GATING, and that gate is the whole design. Run ungated on
        production this cost **462 seconds of scanning per hour** (the two
        largest spaces contributed frame scans of 192 s and 89 s and edge scans
        of 81 s and 59 s), and about 420 s of that bought nothing at all:

        the change token is captured BEFORE the scan, so on a space taking
        writes the verdict is STALE BEFORE IT IS STORED. The largest space's
        `frame_slot` moves ~15 tuples/minute and its scan takes 192 s, so
        roughly 48 tuples land during it; the row is written already unusable,
        the readers decline it, and the change gate — seeing the moved token —
        schedules the same scan again next cycle. Measured over 30 minutes, the
        only two spaces whose verdicts were usable were the two quiet ones, and
        they carried 4 of 1,431 generations: **0.3% of the traffic**.

        So a space that proves it cannot hold a verdict is BACKED OFF rather
        than rescanned, and one whose verdict still matches its token is
        skipped for a catalog read. Both decisions live in
        `refresh_type_agreement`; this phase just calls it.

        Removing the phase outright was the first attempt, and it was an
        over-correction: the change gate already skipped the static spaces for
        two catalog reads, so the cost was entirely the busy ones. Taking it
        off the cycle meant the first write to a quiet space killed its
        absorption silently and permanently, with nothing to restore it but a
        manual trigger. The backoff keeps the cheap case working and stops only
        the hopeless one, and it expires, so a space that goes quiet recovers
        on its own.

        Making this work on a busy space needs the invariant MAINTAINED rather
        than inferred — a `type_agrees` flag set where `frame_type_uuid` is
        derived, with a partial index, so the answer is exact and current by
        construction. That is a write-path change and a backfill, and it buys
        the general pipeline only: the FTS fast path never consults this.
        """
        if not self._pool:
            return None
        from vitalgraph.db.sparql_sql.edge_type_agreement import (
            refresh_type_agreement)

        results: List[Dict] = []
        for sid in timed_spaces("type_agreement", space_ids):
            try:
                async with self._pool.acquire() as conn:
                    results.extend(await refresh_type_agreement(
                        conn, sid, force=force))
            except Exception as exc:
                # One space must not stop the rest; its verdict simply ages out
                # by token, which reads as "do not absorb".
                logger.warning("Type agreement refresh failed for %s: %s", sid, exc)
        scanned = [r for r in results if "skipped" not in r]
        if not scanned:
            return None
        return {"scanned": scanned,
                "skipped": len(results) - len(scanned)}

    async def _run_pattern_verdict_refresh(self, space_ids: List[str]) -> Optional[Dict]:
        """Decide pending and out-of-date pattern verdicts (`pattern_verdict`).

        A verdict says a query pattern is implied by others, so the planner may
        drop it. It is a full check for a counterexample, which is why it runs
        here and not on the query path, under the maintenance budget. It is
        valid only while the space's write log is unchanged, so on a space
        taking writes it goes out of date and is checked again next cycle.
        A space without the write log or the table is skipped for a catalog read.
        """
        if not self._pool:
            return None
        from vitalgraph.db.sparql_sql.pattern_verdict import refresh
        out: Dict[str, List[Dict]] = {}
        for sid in space_ids:
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        got = await refresh(conn, sid)
                if got:
                    out[sid] = got
            except Exception as exc:
                # One space must not stop the rest; its verdicts stay out of
                # date, which reads as "keep the pattern".
                logger.warning("Pattern verdict refresh failed for %s: %s", sid, exc)
        return out or None

    async def _run_stats_recompute(self, space_ids: List[str],
                                   force: bool = False) -> Optional[Dict]:
        """Rebuild `rdf_stats` from the quads. Replaces integrity + prune + rebuild.

        `planning/planning_performance/rdf_stats_recompute_not_accumulate_plan.md`.

        There is nothing to audit, prune or repair any more: the table is
        derived in one statement, bounded by a LIMIT, with absence meaning
        exactly one thing. The three steps this replaces existed to manage an
        accumulator that could not validate itself and, under normal update
        churn, ratcheted to zero (`issues/142`).

        CHANGE-GATED. A recompute over the whole quad table is a full scan, so
        it obeys `maintenance_incremental_only_plan.md`'s category-2 rule: it
        runs only when quads were written, and it is cheaper than what it
        replaces (a resync at 19.6-49.0 s PLUS a prune PLUS an audit PLUS an
        oversized repair, every cycle). Measured at 13-20 s across three
        production spaces, flat in quad count.

        SCHEDULE-GATED TOO, per space and independently. Each space runs on its
        own long interval, phase-offset by a hash of its space id, so the spaces
        spread themselves across the interval instead of taking turns in a
        queue. Two gates, in cost order: the schedule is free, the change probe
        is one `pg_stat` read, the recompute is the scan.

        This used to do at most ONE space per cycle -- it returned after the
        first space that actually recomputed. That bounded the cycle, but it
        also meant N changed spaces took N cycles to cover regardless of how
        cheap they were, and which space went first was an artefact of dict
        order rather than anything about the space. Independent schedules give
        the same bound in practice (they rarely coincide) without the queue.
        `STATS_RECOMPUTE_CYCLE_BUDGET_S` is the backstop for when they do.
        """
        from ..db.sparql_sql.sync_stats_tables import recompute_stats_tables

        # Spaces run on INDEPENDENT hash-phased schedules, so "due" is a
        # property of the space and its own clock, not of a position in a queue.
        # Usually none or one is due; occasionally two coincide, and that is
        # fine — they are separate tables and the schedules spread the rest.
        # FORCE bypasses both gates. `trigger_maintenance` is documented as
        # bypassing freshness checks, and an operator who names a space and gets
        # silence has been told the opposite of the truth — the schedule would
        # simply decline until that space's next slot, up to an interval away.
        # This is why the parameter exists rather than the caller pre-seeding
        # the schedule.
        due: List[str] = list(space_ids) if force else []
        for sid in ([] if force else space_ids):
            if sid in _recompute_slot:
                if stats_recompute_due(sid):
                    due.append(sid)
                continue
            # FIRST SIGHT this process. The schedule lives in memory, so every
            # space would be "due" immediately after a restart — which is the
            # clustering the phase offset exists to prevent, arriving by another
            # door, and worst on a deploy that restarts several instances.
            #
            # So a space seen for the first time waits for its next boundary
            # instead, UNLESS its stats table is empty. Empty is not stale: the
            # join reorder has nothing at all to plan with, and waiting an
            # interval for the first fill is a real cost. Stale-but-populated
            # can wait, which is the whole premise of recomputing periodically.
            try:
                async with self._pool.acquire() as conn:
                    empty = not await conn.fetchval(
                        f"SELECT EXISTS(SELECT 1 FROM {space_prefix(sid)}_rdf_stats)")
            except asyncpg.UndefinedTableError:
                mark_stats_recompute_done(sid)
                continue
            except Exception as exc:
                # Cannot tell — treat as populated. Guessing "empty" here would
                # make an unreachable database produce the herd.
                #
                # WARNING, not DEBUG. Production runs at INFO, and this is a
                # repair step degrading: the space now waits a whole interval
                # before its first recompute, and if its stats really were empty
                # the join reorder plans on nothing for that interval. That is
                # `issues/144` exactly — a dead path whose only trace was
                # invisible at the level production logs at.
                logger.warning(
                    "Stats recompute first-sight probe FAILED for %s (%s: %s) — "
                    "cannot tell whether rdf_stats is empty, so it waits for "
                    "its next scheduled slot instead of running now",
                    sid, type(exc).__name__, exc)
                mark_stats_recompute_done(sid)
                continue
            if empty:
                due.append(sid)
            else:
                mark_stats_recompute_done(sid)
        if not due:
            return None

        started = time.monotonic()
        done: List[Dict] = []
        for i, space_id in enumerate(timed_spaces("stats_recompute", due)):
            # Budget checked BEFORE starting, never mid-recompute: a partial
            # recompute is not a thing — it is one transaction — so the choice
            # is to start it or not. The unstarted ones keep their slot and stay
            # due, so nothing is dropped.
            if done and (time.monotonic() - started) > STATS_RECOMPUTE_CYCLE_BUDGET_S:
                logger.info(
                    "Stats recompute DEFERRED for %d space(s) (%s) — the "
                    "%.0fs cycle budget went on %d space(s). They keep their "
                    "slot and run next cycle; this is a deferral, not a skip",
                    len(due) - i, ", ".join(due[i:][:5]),
                    STATS_RECOMPUTE_CYCLE_BUDGET_S, len(done))
                break
            # A recompute that TIMED OUT is backed off (`issues/351`), as the
            # probes are (`issues/270`). It stayed due, so the identical full
            # scan ran again next cycle and timed out again. It stays due here
            # too, but waits out the back-off. Not for an operator-forced run.
            if not force:
                wait = probe_backed_off("stats_recompute", space_id)
                if wait:
                    logger.info(
                        "Stats recompute for %s backed off for another %.0fs "
                        "after a timeout; rdf_stats keeps its previous counts",
                        space_id, wait)
                    continue
            # Each space's recompute is a full scan: let in-flight large writes
            # finish first (plan P1.5). Not for an operator-forced run.
            if not force:
                await self._yield_to_writes(f"stats_recompute({space_id})")
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        if not force and not await probe_data_changed(
                                conn, space_id, "stats_recompute"):
                            # Nothing written since the last one, so the table is
                            # already right. Consume the slot: re-deciding this
                            # every cycle is what the schedule exists to stop.
                            mark_stats_recompute_done(space_id)
                            continue
                        result = await recompute_stats_tables(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
            except asyncpg.UndefinedTableError:
                mark_stats_recompute_done(space_id)
                continue  # space has no stats tables (e.g. non-KG) — skip
            except Exception as exc:
                # NOT silent. This is now the ONLY thing keeping rdf_stats
                # correct; if it stops working there is no audit behind it to
                # notice (`issues/148` is the record of what a quiet failure
                # here costs).
                logger.warning(
                    "Stats recompute FAILED for %s (%s: %s) — the join reorder "
                    "will plan on whatever is currently in rdf_stats until the "
                    "next cycle",
                    space_id, type(exc).__name__, exc, exc_info=True)
                mark_probe_converged(space_id, "stats_recompute", False)
                if is_timeout(exc):
                    delay = note_probe_timeout("stats_recompute", space_id)
                    logger.warning(
                        "Stats recompute for %s timed out; backing off %.0fs "
                        "before the next attempt", space_id, delay)
                # NOT marked done: a failure must stay due so the next cycle
                # retries it. Marking it here would turn one transient error
                # into a whole interval of planning on a stale table.
                continue
            clear_probe_backoff("stats_recompute", space_id)
            mark_probe_converged(space_id, "stats_recompute", True)
            mark_stats_recompute_done(space_id)
            done.append({"space_id": space_id, **result})
        if not done:
            return None
        # Shape kept for one space so existing readers of this summary still
        # work; `spaces` carries the rest.
        return {**done[0], "spaces": [d["space_id"] for d in done]} \
            if len(done) == 1 else {"spaces": [d["space_id"] for d in done],
                                    "results": done}

    async def _run_value_stats_refresh(self, space_ids: List[str]) -> Optional[Dict]:
        """Rebuild the value histograms for the single worst-drifted space.

        THE MIDDLE CASE, which nothing else covers. A bulk load rebuilds these
        (`add_rdf_quads_batch_bulk`), and `apply_freshness` keeps a drifted
        histogram SAFE at read time by scaling it for growth or withdrawing it
        on a shape change. Neither ever makes one ACCURATE again. A space that
        accumulates small writes therefore degrades permanently: estimates get
        withdrawn, every range criterion falls back to an exact count, and the
        traversal criterion gate stops seeing a measured criterion at all.

        There is no incremental form — bucket boundaries move as the
        distribution does (`stats_table_freshness_plan.md`, candidate 4) — so
        repair is a full rebuild, which is why it belongs here rather than on a
        write path. Measured: 1.3 s on 2.5M quads, 9.3 s on 19.6M.

        DETECTION IS FREE AND USES WHAT IS ALREADY STORED. `pred_rows` is the
        predicate's row count as of the build; `rdf_pred_stats` holds the count
        as of the last `recompute_stats_tables` -- NOT maintained on every
        write, so drift is only visible here once a recompute has run. Their
        ratio is the drift, and both tables are tiny, so this is one small
        indexed join per space with no scan of anything.

        The threshold is deliberately far above the read path's. `DRIFT_EPSILON`
        (2%) decides whether a shape probe is worth a query; this decides
        whether seconds of rebuild are worth spending, and rebuilding for a 2%
        change would mean rebuilding constantly. Growth up to this point is
        already CORRECTED by scaling rather than merely tolerated, so waiting
        costs accuracy only for a genuine shape change — which the read-time
        guard withdraws rather than serving wrong.
        """
        from ..db.sparql_sql.sync_value_stats import resync_value_stats

        worst_space, worst_drift, worst_n = None, 0.0, 0
        for space_id in space_ids:
            try:
                async with self._pool.acquire() as conn:
                    row = await conn.fetchrow(f"""
                        SELECT count(*) AS n,
                               max(abs(ps.row_count::float8 / vs.pred_rows - 1)) AS d
                        FROM {space_prefix(space_id)}_rdf_value_stats vs
                        JOIN {space_prefix(space_id)}_rdf_pred_stats ps
                          ON ps.predicate_uuid = vs.predicate_uuid
                        WHERE vs.pred_rows IS NOT NULL AND vs.pred_rows > 0
                          AND abs(ps.row_count::float8 / vs.pred_rows - 1)
                              > {VALUE_STATS_DRIFT_THRESHOLD}""")
            except Exception:
                continue          # no histograms yet, or a non-KG space
            if row and row["n"] and (row["d"] or 0) > worst_drift:
                worst_space, worst_drift, worst_n = space_id, row["d"], row["n"]

        if not worst_space:
            return None

        # Guarded, unlike the neighbouring steps, because of the hazard this
        # cycle documents about itself: one `except` covers the whole run, so a
        # throw here would silently skip every step after it. A full rebuild is
        # up to 9.3 s of real work against a live pool, which makes it the most
        # plausible place in the cycle to time out — and losing an accurate
        # histogram must not also cost the vector reindex and the cleanup.
        try:
            async with self._pool.acquire() as conn:
                async with maintenance_timeouts(conn):
                    built = await resync_value_stats(conn, worst_space)
        except Exception as exc:
            logger.warning("Value stats refresh failed for %s: %s — estimates "
                           "stay scaled or withdrawn until the next cycle",
                           worst_space, exc)
            return {"space_id": worst_space, "drifted_histograms": worst_n,
                    "failed": f"{type(exc).__name__}: {exc}"}
        # The rebuild moves the reference every cached freshness verdict was
        # taken against, so they have to go with it.
        try:
            from ..db.sparql_sql.generator import invalidate_stats_cache
            invalidate_stats_cache(worst_space)
        except Exception:
            pass
        result = {"space_id": worst_space, "drifted_histograms": worst_n,
                  "worst_drift": round(worst_drift, 3), "rebuilt": built}
        logger.info("Value stats refresh: %s — %d histogram(s) past %.0f%% "
                    "drift (worst %.2fx), rebuilt %s",
                    worst_space, worst_n, VALUE_STATS_DRIFT_THRESHOLD * 100,
                    1 + worst_drift, built)
        return result

    async def _run_edge_integrity(self, space_ids: List[str]) -> Optional[Dict]:
        """Resync the single worst-drifted {space}_edge table, if any.

        The edge table is a denormalized mirror of the edge quads that several
        write paths (SPARQL UPDATE, single/batch quad inserts historically) did
        not keep in sync, so it can silently drift behind rdf_quad and make the
        edge-table query rewrite under-count. Here we cheaply measure drift for
        each space and backfill the worst one per cycle, so a stale table
        self-heals in the background.

        Uses backfill_edge_table (a plain INSERT ... ON CONFLICT DO NOTHING,
        ROW EXCLUSIVE lock only) rather than the TRUNCATE-based
        resync_edge_table, so concurrent edge-rewrite queries are NOT blocked
        while it runs.  Backfill only *adds* missing edges — deletes stay in
        sync via sync_edge_table_before_delete, so there are no orphans to prune.
        """
        from ..db.sparql_sql.sync_edge_table import (
            edge_table_drift, edge_table_orphan_rate,
            edge_table_untyped_rate, backfill_edge_table,
            cleanup_orphan_edges, edge_table_dangling_endpoints,
            unreferenced_kg_objects, VITALTYPE_URI)

        # Spaces whose SPARQL UPDATEs deferred a delete the per-subject hooks
        # could not reach. This used to run INLINE in the update request, where
        # it was O(edge table) — 181,212 ms over 4.98M rows with zero orphans
        # against a 60 s command_timeout, so it never completed and never
        # cleaned anything (issues/079). Here it is bounded per pass and the
        # connection is not answering a user.
        #
        # Capped per cycle because each pass is real work (~12 s per 100k-row
        # window). Whatever is not swept this tick is put back, so nothing is
        # dropped — it just waits for the next one.
        from ..db.sparql_sql.sync_edge_table import (
            take_sweep_pending, mark_sweep_needed)
        pending = take_sweep_pending()
        from ..db.sparql_sql.sync_frame_slot_table import (
            cleanup_stale_frame_slot)
        for sid in timed_spaces("referential_sweep", sorted(pending)[:_SWEEP_SPACES_PER_CYCLE]):
            try:
                async with self._pool.acquire() as conn:
                    # THE SPACE MAY HAVE GONE since it was marked pending
                    # (`issues/253`). Sweeping a dropped space logs
                    # `relation "..." does not exist` once per table per cycle,
                    # and PostgreSQL records every failed statement server-side
                    # even though this `except` swallows it.
                    from ..db.sparql_sql.space_presence import space_tables_present
                    if not await space_tables_present(conn, sid):
                        logger.debug("referential sweep: space %s is gone, "
                                     "skipping", sid)
                        continue
                    # frame_slot BEFORE edges, and the order is load-bearing:
                    # a frame_slot row is validated against the edge table, so
                    # cleaning it after the edges it reads have gone makes it
                    # look stale for the wrong reason and the two passes
                    # disagree about why. This ordering came from the inline
                    # cleanup that used to run in execute_sparql_update; moving
                    # the sweep here dropped that half entirely, leaving it
                    # called from NOWHERE (issues/064) — and retiring
                    # `frame_entity` for `frame_slot` (issues/183) did it a
                    # second time, because this call kept RESOLVING against the
                    # old module and so swept a table that no longer exists.
                    async with maintenance_timeouts(conn):
                        stale = await cleanup_stale_frame_slot(conn, sid)
                        removed = await cleanup_orphan_edges(conn, sid)
                if stale:
                    logger.info("Frame-slot integrity: swept %d stale row(s) "
                                "from %s after a WHERE-bound delete", stale, sid)
                if removed:
                    logger.info("Edge integrity: swept %d orphan(s) from %s "
                                "after a WHERE-bound delete", removed, sid)
            except Exception as e:
                logger.warning("referential sweep for %s failed: %s", sid, e)
        for sid in sorted(pending)[_SWEEP_SPACES_PER_CYCLE:]:
            mark_sweep_needed(sid)

        worst_space = None
        worst_drift = 0
        stale_space = None
        # Tracked independently of drift — see the note at the selection below.
        worst_orphan_space = None
        worst_orphan_rate = 0.0
        for space_id in timed_spaces("edge_integrity", space_ids):
            # Backed off after a timeout (`issues/270`); see `log_probe_failure`.
            if probe_backed_off("edge_integrity", space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        # `issues/143` rec #1, same gate as the slot-sort walk:
                        # this is a count(DISTINCT (subject,context)) over ~50M
                        # rows, measured at 17.7s. With no quad writes there is
                        # nothing new to count.
                        if not await probe_data_changed(
                                conn, space_id, "edge_table_drift"):
                            continue
                        src_quads, edge_rows = await edge_table_drift(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        mark_probe_converged(
                            space_id, "edge_table_drift",
                            (src_quads - edge_rows) <= EDGE_DRIFT_MIN_ABS)
                        # EVERY STATEMENT BELOW IS INSIDE THE BUDGET TOO
                        # (`issues/356`). They used to sit after this block, so
                        # they ran on the pool's restored fence, production's
                        # 60 s user-query limit. `unreferenced_kg_objects` takes
                        # 65.4 s on the main KG space (7.99 M edge rows), so the
                        # probe was cancelled on every attempt there from at
                        # least 2026-11-20, ~155 s each, and never reported.
                        #
                        # Counts agreeing does not mean the rows are right. A space
                        # reloaded in place leaves an edge table that is a faithful
                        # materialisation of the PREVIOUS contents — same size,
                        # disjoint set, every count check green and every frame
                        # traversal returning nothing (issues/041). Only a
                        # referential probe sees that.
                        orphan_rate = await edge_table_orphan_rate(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        # Capability, NOT drift. A NULL edge_type_uuid means the row
                        # will not match a typed traversal; it does not mean the row
                        # is stale. The usual cause is simply that the column was
                        # added by a migration and not yet backfilled, in which case
                        # every row reads NULL and nothing is wrong. Orphan
                        # detection stays with the referential probe above.
                        untyped_rate = await edge_table_untyped_rate(conn, space_id)
                        # THE TWO REPORT-ONLY PROBES HAVE THEIR OWN GATE
                        # (`issues/356`). Together they are ~113 s on the main KG
                        # space, and they never trigger a repair. Under the drift
                        # gate alone they would follow its convergence: while a
                        # backfill is catching up, the drift probe runs every
                        # cycle, and on a continuously written space so would
                        # these. Their own interval-gated key holds them to
                        # `PROBE_MIN_INTERVAL_S` regardless.
                        dangling = unref = None
                        if await probe_data_changed(
                                conn, space_id, "edge_referential"):
                            # Is the graph still CONNECTED — a different question
                            # from both probes above, and the one nothing was
                            # asking. They ask whether a row is stale; this asks
                            # whether the node it points at still exists. A row
                            # can be a faithful copy of a live edge quad and still
                            # reference a deleted node.
                            #
                            # Production carried 298 such rows of 3,466,543,
                            # holding up 298 intact frames and 828 intact slots,
                            # and nothing detected them — they surfaced through an
                            # entity_slot_sort shortfall several inferences away
                            # (`issues/212`).
                            dangling = await edge_table_dangling_endpoints(
                                conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                            # And the shape that probe CANNOT see. It follows
                            # arrows, so it needs one to follow; an edge OBJECT
                            # deleted whole leaves nothing dangling and an
                            # unreachable subgraph in silence. Measured on a dev
                            # space the dangling probe had just called clean: 3
                            # frames that nothing pointed at, holding 5 slots
                            # with values.
                            unref = await unreferenced_kg_objects(
                                conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                            # Report-only: nothing is left outstanding.
                            mark_probe_converged(
                                space_id, "edge_referential", True)
            except asyncpg.UndefinedTableError:
                continue  # space has no edge table (e.g. non-KG) — skip
            except Exception as exc:
                log_probe_failure("edge_integrity", space_id, exc)
                continue
            clear_probe_backoff("edge_integrity", space_id)
            if unref and (unref["frames"] or unref["slots"]):
                # REPORTS, like its sibling, and for the same reason: what is
                # unreachable is still DATA, and deleting it destroys the only
                # evidence of how it got that way.
                #
                # An UNDER-COUNT by construction — a frame whose parent is
                # itself unreachable still has an incoming edge — so a small
                # number is a floor, not a measurement. Exact reachability is
                # the O(graph) walk `issues/151` took out of this loop.
                logger.warning(
                    "UNREACHABLE OBJECTS: %s has %d frame(s) and %d slot(s) "
                    "that NO edge points at. A frame is reached by "
                    "Edge_hasEntityKGFrame or Edge_hasKGFrame and a slot by "
                    "Edge_hasKGSlot, so these cannot be reached by any "
                    "entity-led read. Either an edge object was deleted whole "
                    "or they were written without one. This is a FLOOR: "
                    "anything hanging below them is unreachable too and not "
                    "counted. See issues/212.",
                    space_id, unref["frames"], unref["slots"])
            if dangling and (dangling["dangling_source"] or dangling["dangling_dest"]):
                # REPORTS, does not repair and does not gate. Deleting a
                # dangling row would destroy the only remaining evidence of
                # what was orphaned, and the surviving frames and slots below
                # it would still be unreachable — a tidier table describing the
                # same broken graph. Repair is a data decision, not a
                # maintenance one (`issues/212`).
                logger.warning(
                    "edge_table DANGLING ENDPOINTS: %s has %d row(s) whose "
                    "SOURCE node has no quads and %d whose DEST node has none. "
                    "The rows are not stale — the nodes they point at were "
                    "deleted without cascading. Anything below them is "
                    "unreachable from an entity and invisible to every "
                    "entity-led read. NOT repaired here: see issues/212.",
                    space_id, dangling["dangling_source"],
                    dangling["dangling_dest"])
            if untyped_rate > EDGE_UNTYPED_WARN_PCT:
                # Reported, never acted on, and deliberately not called drift.
                # Three conditions produce it and only one is actionable: the
                # column is not backfilled yet (actionable — a rebuild fixes
                # it), the space carries no vitaltype triples at all (nothing to
                # backfill FROM, so the rebuild would be a no-op), or the rows
                # are orphaned (the referential probe establishes that, not this
                # number). Rebuilding on this signal alone would churn healthy
                # tables.
                #
                # The first two ARE separable, cheaply, and this used to lump
                # them together — so it advised a rebuild that could not
                # possibly help, once per cycle, forever, for every ephemeral
                # inttest_* space in the database. A recurring INFO nobody can
                # act on is how the ones that matter get skimmed past.
                # A FRESH connection, deliberately. `conn` above belongs to the
                # `async with` that has already exited, so using it here raised
                # InterfaceError and — because one `except` wraps the whole
                # cycle — took edge integrity, frame-entity integrity, stats
                # prune, vector reindex and cleanup down with it, every cycle.
                # Not inside the try above either: that one means "this space
                # has no edge table" and would swallow a real failure here.
                async with self._pool.acquire() as probe_conn:
                    has_vitaltype = await probe_conn.fetchval(f"""
                        SELECT EXISTS (
                            SELECT 1 FROM {space_prefix(space_id)}_rdf_quad q
                            JOIN {space_prefix(space_id)}_term t
                              ON t.term_uuid = q.predicate_uuid
                            WHERE t.term_text = $1 LIMIT 1)
                    """, VITALTYPE_URI)
                if not has_vitaltype:
                    # Nothing to derive a type from. Permanent and expected for
                    # an export that carries only rdf:type, so it is not news.
                    logger.debug(
                        "edge table for %s is %.1f%% untyped, and the space has "
                        "no vitaltype triples at all — nothing to backfill from",
                        space_id, 100.0 * untyped_rate)
                else:
                    logger.info(
                        "edge table for %s has %.1f%% rows with no "
                        "edge_type_uuid, so typed traversals will not match "
                        "them, and the space DOES carry vitaltype triples — so "
                        "the column is unbackfilled rather than underivable. "
                        "Not itself evidence of staleness; "
                        "scripts/rebuild_edge_tables.py --space %s repopulates "
                        "it (and drops orphans, if there are any).",
                        space_id, 100.0 * untyped_rate, space_id)
            if orphan_rate > EDGE_ORPHAN_STALE_PCT:
                stale_space = stale_space or (space_id, orphan_rate)
                continue
            # Orphan cleanup is selected SEPARATELY from drift, because drift
            # cannot see orphans: an orphan is an extra row, so it makes
            # `src_quads - edge_rows` smaller, and a space with orphans but no
            # missing edges scores as healthier than one with neither. They can
            # also cancel exactly, which is the whole reason edge_table_drift
            # missed this for so long.
            if orphan_rate > 0 and orphan_rate > worst_orphan_rate:
                worst_orphan_rate, worst_orphan_space = orphan_rate, space_id
            drift = src_quads - edge_rows
            if drift > max(EDGE_DRIFT_MIN_ABS, int(EDGE_DRIFT_MIN_PCT * src_quads)):
                if drift > worst_drift:
                    worst_drift, worst_space = drift, space_id

        if stale_space:
            # Backfill only ADDS rows, so it cannot repair a table whose
            # existing rows are all wrong. This needs a full rebuild, which
            # takes ACCESS EXCLUSIVE and blocks edge-rewrite queries — so it is
            # logged loudly rather than done silently on a maintenance tick.
            sid, rate = stale_space
            logger.error(
                "edge table for %s is STALE, not merely behind: %.0f%% of "
                "sampled rows reference quads that no longer exist. Every frame "
                "traversal on this space returns zero rows with no error. "
                "Backfill cannot fix this; repair with:\n"
                "    python scripts/rebuild_edge_tables.py --space %s\n"
                "See issues/041.", sid, rate * 100, sid)

        if not worst_space:
            # No space needs edges ADDED — but one may still need orphans
            # removed, and that is the case this returned early on. Orphans do
            # not produce positive drift (they are extra rows), so "nothing to
            # backfill" was silently read as "the edge tables are fine".
            if not worst_orphan_space:
                return None
            async with self._pool.acquire() as conn:
                async with maintenance_timeouts(conn):
                    removed = await cleanup_orphan_edges(conn, worst_orphan_space)
            if not removed:
                return None
            logger.info("Edge integrity: removed %d orphaned row(s) from %s "
                        "(no backfill needed)", removed, worst_orphan_space)
            return {"space_id": worst_orphan_space, "orphans_removed": removed}

        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "edge_backfill", process_subtype=worst_space,
                instance_id=self._instance_id, status="running")
            await self._tracker.mark_running(process_id, self._instance_id)
        try:
            # Non-blocking backfill (ROW EXCLUSIVE only) — edge-rewrite queries
            # keep running while missing edges are added.
            #
            # Then the delete side. Backfill only ADDS, so for years this
            # "self-heal" reconciled exactly half of what it claimed: a SPARQL
            # UPDATE whose subjects are WHERE-bound is deferred here, and its
            # inserts were eventually backfilled while its deletes left edge
            # rows pointing at quads that no longer exist. 20,461 of them had
            # accumulated across four spaces (issues/064). Also bounded and
            # ROW EXCLUSIVE, so it cannot block readers either.
            async with self._pool.acquire() as conn:
                # Same budget as the probe above (`issues/149`). A repair left on
                # the read path's fences is the defect that let entity_slot_sort
                # sit at 40k rows against a 2.83M target while its probe
                # reported the gap correctly every cycle.
                async with maintenance_timeouts(conn):
                    inserted = await backfill_edge_table(
                        conn, worst_space, timeout=PROBE_CLIENT_TIMEOUT_S)
                    removed = await cleanup_orphan_edges(conn, worst_space)
                # The orphan target is usually a DIFFERENT space, because the
                # two problems are selected on different evidence.
                if worst_orphan_space and worst_orphan_space != worst_space:
                    removed += await cleanup_orphan_edges(conn, worst_orphan_space)
            result = {"space_id": worst_space, "drift": worst_drift,
                      "edges_added": inserted, "orphans_removed": removed}
            if self._tracker and process_id:
                await self._tracker.mark_completed(process_id, result_details=result)
            logger.info("Edge integrity: %s (drift=%d → +%d edges, -%d orphans)",
                        worst_space, worst_drift, inserted, removed)
            return result
        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("Edge integrity backfill failed for %s: %s", worst_space, e)
            return {"space_id": worst_space, "error": str(e)}

    async def _run_frame_slot_integrity(self, space_ids: List[str]) -> Optional[Dict]:
        """Report drift and orphans in `{space}_frame_slot`. DETECTION ONLY.

        The incremental paths in `sync_frame_slot_table` are what keep this
        table current; this is the safety net that says when they have not.

        This step does NOT repair; `_run_frame_slot_backfill` runs straight
        after it and does. They are separate because they answer different
        questions, and one of them has no automatic answer.

        MISSING rows a backfill fixes. ORPHANS — rows whose defining edge is
        gone — it cannot: `backfill_frame_slot_table` only ever ADDS. Those are
        removed by `cleanup_stale_frame_slot` in the sweep, or by a full
        `scripts/migrate_frame_slot_table.py --space X --apply` when the table
        has diverged badly enough to want rebuilding.

        So a non-zero orphan rate reported here and NOT fixed by the next
        cycle's backfill is a real signal, not a gap.

        Reporting a problem nobody fixes automatically is still worth doing:
        `issues/041` is a table that was faithfully wrong with a matching row
        count, and nothing said so.
        """
        from ..db.sparql_sql.sync_frame_slot_table import (
            frame_slot_drift, frame_slot_orphan_rate)

        findings: Dict[str, Dict] = {}
        for space_id in timed_spaces("frame_slot_integrity", space_ids):
            # Backed off after a timeout (`issues/270`); see `log_probe_failure`.
            if probe_backed_off("frame_slot_integrity", space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        # GATED ON WRITES (`issues/143` rec 1). This is the
                        # SECOND call site of `frame_slot_drift`: the one in
                        # `_run_frame_entity_integrity` has carried the gate
                        # since `issues/150`, and this one never did — so the
                        # same full scan ran twice a cycle, once gated and once
                        # not. Measured on production: 34,979 calls at 2,304 ms
                        # = 22.4 hours, on `testspace`, whose quad table has a
                        # write watermark of ZERO. It has never been written to.
                        #
                        # Its own convergence test is the next `if` below —
                        # counts equal and no orphans — so the gate can be told
                        # exactly when there is nothing left to find.
                        if not await probe_data_changed(
                                conn, space_id, "frame_slot_integrity"):
                            continue
                        # CLIENT-side timeout, not just the server fence above.
                        # The pool's 60s `command_timeout` cancels in the
                        # DRIVER whatever the server is told (`issues/149`), so
                        # a probe that runs proportional to the space needs its
                        # own. This was missing because the coverage test
                        # looked for `frame_entity_drift(` while the code said
                        # `frame_slot_drift(` — the rename is what exposed it.
                        expected, actual = await frame_slot_drift(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        orphan_rate = await frame_slot_orphan_rate(conn, space_id)
                        mark_probe_converged(
                            space_id, "frame_slot_integrity",
                            expected == actual and orphan_rate == 0.0)
            except asyncpg.UndefinedTableError:
                continue          # space not migrated — the rewrite declines
            except Exception as exc:
                log_probe_failure("frame_slot_integrity", space_id, exc)
                continue
            clear_probe_backoff("frame_slot_integrity", space_id)
            if expected == actual and orphan_rate == 0.0:
                continue
            findings[space_id] = {"expected": expected, "actual": actual,
                                  "orphan_rate": round(orphan_rate, 4)}

        if not findings:
            return None
        for sp, f in findings.items():
            repair = frame_slot_repair_text(sp, f["expected"], f["actual"],
                                            f["orphan_rate"])
            logger.warning(
                "frame_slot integrity: %s expected %d rows, has %d, orphan rate "
                "%.2f%% — the frame-slot collapse is serving from a table that "
                "does not match the data. %s",
                sp, f["expected"], f["actual"], f["orphan_rate"] * 100, repair)
        return {"spaces": findings}

    async def _run_frame_slot_backfill(self, space_ids: List[str]) -> Optional[Dict]:
        """Backfill the single worst-drifted {space}_frame_slot table, if any.

        Same shape as _run_edge_integrity: measure drift cheaply per space and
        backfill the worst one per cycle with the non-blocking
        `backfill_frame_slot_table` (ROW EXCLUSIVE, no TRUNCATE), so
        frame-slot-rewrite queries are not blocked. No-op for spaces without
        connector-frame data (drift 0). `frame_slot` is derived from the edge
        table, so this runs after the edge integrity step.

        The STEP and PROBE names keep the `frame_entity` spelling: they are
        identifiers a running deployment has already persisted and gated on, so
        renaming them is a migration, not a rename. The table they act on is
        `frame_slot` (`issues/183`).
        """
        from ..db.sparql_sql.sync_frame_slot_table import (
            frame_slot_drift, frame_slot_orphan_rate,
            backfill_frame_slot_table)

        worst_space = None
        worst_drift = 0
        residue_space = None
        residue_drift = 0
        stale_space = None
        for space_id in timed_spaces("frame_slot_backfill", space_ids):
            # Backed off after a timeout (`issues/270`); see `log_probe_failure`.
            if probe_backed_off("frame_entity_integrity", space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        if not await probe_data_changed(
                                conn, space_id, "frame_entity_drift"):
                            continue
                        expected, actual = await frame_slot_drift(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        # Converged only when nothing is missing, or when what
                        # is missing has already proved unrepairable at this
                        # exact size. It used to be "drift <= 1000", which
                        # declared a quiet space with a residue converged and
                        # stopped looking at it for good (`issues/263`).
                        _d = expected - actual
                        mark_probe_converged(
                            space_id, "frame_entity_drift",
                            _d <= 0 or _frame_slot_residue_futile.get(space_id) == _d)
                    # Counts agreeing does not mean the rows are RIGHT. A space
                    # reloaded in place — or under a new graph URI — leaves this
                    # table a faithful materialisation of the PREVIOUS contents:
                    # same size, disjoint set, drift 0, every traversal empty
                    # (issues/041). Only a referential probe sees that, and
                    # until now only the edge table had one.
                    orphan_rate = await frame_slot_orphan_rate(conn, space_id)
            except asyncpg.UndefinedTableError:
                continue  # no frame_entity table (e.g. non-KG) — skip
            except Exception as exc:
                log_probe_failure("frame_entity_integrity", space_id, exc)
                continue
            clear_probe_backoff("frame_entity_integrity", space_id)
            if orphan_rate > EDGE_ORPHAN_STALE_PCT:
                stale_space = stale_space or (space_id, orphan_rate)
                continue
            drift = expected - actual
            if drift > max(EDGE_DRIFT_MIN_ABS, int(EDGE_DRIFT_MIN_PCT * expected)):
                _frame_slot_residue_cycles.pop(space_id, None)
                if drift > worst_drift:
                    worst_drift, worst_space = drift, space_id
            elif drift > 0:
                # BELOW THE THRESHOLD, BUT PERSISTENT (`issues/263`). The
                # threshold keeps a full-scan backfill from chasing rows a
                # write has not finished deriving — but those resolve within a
                # cycle, and a residue does not. `lead_prod` carried 921
                # missing rows for a month under a threshold of ~11,200, warned
                # about 3,402 times, and was never repaired. So a gap that
                # survives FRAME_SLOT_RESIDUE_CYCLES cycles is backfilled
                # anyway, unless a backfill at this exact drift already
                # inserted nothing (then retrying would just repeat the scan).
                n = _frame_slot_residue_cycles.get(space_id, 0) + 1
                _frame_slot_residue_cycles[space_id] = n
                if (n >= FRAME_SLOT_RESIDUE_CYCLES
                        and _frame_slot_residue_futile.get(space_id) != drift
                        and residue_space is None):
                    residue_space, residue_drift = space_id, drift
            else:
                _frame_slot_residue_cycles.pop(space_id, None)
                _frame_slot_residue_futile.pop(space_id, None)

        if stale_space:
            # Backfill only ADDS rows, so it cannot repair a table whose rows are
            # all wrong; that needs a resync, which TRUNCATEs and takes ACCESS
            # EXCLUSIVE. Unattended on a tick that is a worse outage than the
            # fault, so: log loudly, name the exact command, leave it to an
            # operator. Same reasoning as the edge table.
            sid, rate = stale_space
            logger.error(
                "frame_entity for %s is STALE, not merely behind: %.0f%% of "
                "sampled rows derive from quads that no longer exist in their "
                "context. Frame traversals on this space return zero rows with "
                "no error, and the drift check reads healthy because the counts "
                "agree. Backfill cannot fix it; repair with:\n"
                "    python scripts/repair_derived_tables.py --space %s\n"
                "See issues/041.", sid, rate * 100, sid)

        # A drift above the threshold outranks a persistent residue: it is the
        # bigger hole, and the residue is still there next cycle.
        if not worst_space and residue_space:
            worst_space, worst_drift = residue_space, residue_drift
        if not worst_space:
            return None

        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "frame_entity_backfill", process_subtype=worst_space,
                instance_id=self._instance_id, status="running")
            await self._tracker.mark_running(process_id, self._instance_id)
        try:
            async with self._pool.acquire() as conn:
                async with maintenance_timeouts(conn):
                    inserted = await backfill_frame_slot_table(
                        conn, worst_space, timeout=PROBE_CLIENT_TIMEOUT_S)
            _frame_slot_residue_cycles.pop(worst_space, None)
            if inserted:
                _frame_slot_residue_futile.pop(worst_space, None)
            else:
                # Nothing insertable at this drift: the gap is not a missing
                # row the builder's join can produce. Do not rescan for it
                # until the drift changes.
                _frame_slot_residue_futile[worst_space] = worst_drift
            result = {"space_id": worst_space, "drift": worst_drift, "rows_added": inserted}
            if self._tracker and process_id:
                await self._tracker.mark_completed(process_id, result_details=result)
            logger.info("Frame-entity integrity: backfilled %s (drift=%d → +%d rows)",
                        worst_space, worst_drift, inserted)
            return result
        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("Frame-entity integrity backfill failed for %s: %s", worst_space, e)
            return {"space_id": worst_space, "error": str(e)}

    async def _run_prop_sort_coverage(self, space_ids: List[str]) -> Optional[Dict]:
        """Record coverage for `entity_prop_sort` and `frame_prop_sort`.

        WITHOUT THIS THE MARKER TABLE IS NEVER WRITTEN. `prop_sort_coverage` was
        created alongside the tables and then nothing recorded into it, which is
        worse than not having it: an operator diagnosing a slow listing found it
        empty and read that as "coverage was never established". An empty table
        that looks like a signal costs more than an absent one.

        MEASURE, RECORD, GATE — in that order and in one place.
        `record_prop_sort_coverage` takes or releases the block from the number
        it just measured, because splitting measurement from gating is what
        produced every marker-lifecycle bug in `issues/161`.

        Cost is the probe, which counts from the QUADS so it cannot be fooled by
        the table it checks: ~1.4 s per space on a 46.9M-quad space.
        """
        from ..db.sparql_sql.fast_prop_sort import record_prop_sort_coverage

        recorded, short = 0, []
        # (shortfall, space_id) per KIND — each has its own bounded batch, and
        # a short entity table says nothing about the frame one.
        worst_short = {"entity": None, "frame": None}
        for space_id in space_ids:
            for label, probe in (
                    ("entity", "entity_prop_sort_coverage"),
                    ("frame", "frame_prop_sort_coverage")):
                try:
                    mod = ("sync_entity_prop_sort" if label == "entity"
                           else "sync_frame_prop_sort")
                    fn = getattr(__import__(
                        f"vitalgraph.db.sparql_sql.{mod}", fromlist=[probe]), probe)
                    async with self._pool.acquire() as conn:
                        async with maintenance_timeouts(conn):
                            # EVERY type, not just the short ones: the marker
                            # needs a positive statement of completeness, and
                            # the gap form is empty exactly when all is well.
                            covs = await fn(conn, space_id, limit=500,
                                            only_gaps=False,
                                            timeout=PROBE_CLIENT_TIMEOUT_S)
                            for cov in covs:
                                key = ("entity_type_uuid" if label == "entity"
                                       else "frame_type_uuid")
                                await record_prop_sort_coverage(
                                    conn, space_id, cov[key],
                                    cov["in_table"], cov["of_type"])
                                recorded += 1
                                if cov["in_table"] < cov["of_type"]:
                                    gap = cov["of_type"] - cov["in_table"]
                                    cur = worst_short[label]
                                    if cur is None or gap > cur[0]:
                                        worst_short[label] = (gap, space_id)
                                    short.append(
                                        f"{space_id}/{label}:{cov['in_table']}"
                                        f"/{cov['of_type']}")
                except asyncpg.UndefinedTableError:
                    continue          # space predates the table
                except Exception as exc:
                    log_probe_failure(f"{label}_prop_sort_coverage", space_id, exc)
                    continue

        if short:
            logger.warning("prop_sort coverage short on %d type(s): %s",
                           len(short), ", ".join(short[:5]))

        # --- REPAIR, one bounded batch for the worst space (`issues/194`) ---
        #
        # This task MEASURED AND GATED AND NEVER REPAIRED. Every sibling derived
        # table has a repairing task -- `_run_edge_integrity`,
        # `_run_frame_slot_backfill`, `_run_entity_slot_sort_integrity` -- and
        # reading the list it was easy to believe these two did as well. They
        # were observed, not fixed, so a short table stayed short indefinitely.
        #
        # BOUNDED, not `backfill_entity_prop_sort`. That one is a single
        # unbounded INSERT ... SELECT over the whole space; under an RDS
        # `statement_timeout` it is killed and rolls back, making zero progress
        # every cycle forever (`issues/151`, and `issues/136` for the same shape
        # in VACUUM). One batch per cycle converges instead.
        #
        # WORST SPACE ONLY, matching the slot-sort task: repair work is serial
        # against the same pool the queries use, and a cycle that tries every
        # space starves reads.
        from ..db.sparql_sql.sync_entity_prop_sort import (
            backfill_entity_prop_sort_batch)
        from ..db.sparql_sql.sync_frame_prop_sort import (
            backfill_frame_prop_sort_batch)
        _batches = {"entity": ("entity_prop_sort", backfill_entity_prop_sort_batch,
                               "entities"),
                    "frame": ("frame_prop_sort", backfill_frame_prop_sort_batch,
                              "frames")}
        repaired = {}
        for kind, target in worst_short.items():
            if target is None:
                continue
            _, space_id = target
            table, fn, noun = _batches[kind]
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        selected, written = await fn(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                repaired[kind] = {"space": space_id, "selected": selected,
                                  "rows": written}
                if selected and not written:
                    # Selected but derived nothing: those subjects carry a
                    # sortable predicate whose object has no term row, so they
                    # stay absent and would be selected again every cycle. Say
                    # so once rather than spinning silently.
                    logger.warning(
                        "%s: %s selected %d %s and wrote 0 rows — they derive "
                        "nothing, so this space cannot converge on its own. "
                        "See issues/194.", table, space_id, selected, noun)
                elif written:
                    logger.info("%s: repaired %s — %d %s, %d rows.",
                                table, space_id, selected, noun, written)
            except asyncpg.UndefinedTableError:
                continue
            except Exception as exc:
                log_probe_failure(f"backfill_{table}_batch", space_id, exc)

        out = {"types_recorded": recorded, "short": len(short)}
        if repaired:
            out["repaired"] = repaired
        return out if recorded else None

    async def _run_entity_slot_sort_integrity(self, space_ids: List[str]) -> Optional[Dict]:
        """Fill {space}_entity_slot_sort one BOUNDED BATCH per cycle.

        `issues/151`. This used to pick the worst-drifted space with an O(graph)
        `WITH RECURSIVE` walk and then repair it with another one. Measured on
        production: 216-303s per walk, 54% of wall-clock, and a user query that
        ran 1.5s idle took 58s alongside it (`issues/150`). It could not be run
        often enough to converge, so the table sat at 40k rows against a ~2.83M
        target for months (`issues/149`, `issues/144`).

        Now:

          DETECT   `entity_slot_sort_coverage` — 1.4 s on a 46.9M-quad space
                   (was 130 ms before the denominator was corrected to exclude
                   frameless entities, 2026-09-08), counts entities from
                   the QUADS, so it cannot be fooled by the derivation it is
                   checking. That independence is `issues/141`'s lesson and the
                   reason drift could report "converged" on a 1%-full table.
          REPAIR   one seeded batch of ONE short type. The seed is the same one
                   the write path has used since `045988f`, measured
                   row-identical against the full walk. Local sizing (P2):
                   100 -> 53ms, 500 -> 30ms, 2000 -> 151ms.

        Drift's full walk is NOT on this path any more. It survives as an
        advisory number elsewhere; nothing gates a repair on it.
        """
        from ..db.sparql_sql.sync_entity_slot_sort import (
            entity_slot_sort_coverage, backfill_entity_slot_sort_batch,
            entity_slot_sort_row_shortfall, entity_slot_sort_gap,
            backfill_entity_slot_sort_missing_slots)
        from ..db.sparql_sql.fast_slot_filter import take_slot_sort_block

        # --- SLOT-LEVEL SHORTFALL, an alarm and NOT a gate (`issues/194`) ---
        #
        # `entity_slot_sort_coverage` below counts ENTITIES, so an entity holding
        # rows for slot type A while missing type B reads as covered and a sort
        # on B returns a short page. This counts at the table's own key
        # (slot_uuid, context_uuid) and sees that.
        #
        # ALARM, NOT A GATE, deliberately. Two reasons:
        #
        #   * it cannot ATTRIBUTE a shortfall to an entity type — a missing slot
        #     has no row, so the table cannot say whose it was — and blocks are
        #     per entity type. Attribution needs the entity->frame->slot walk
        #     that `issues/151` took off this loop.
        #   * the cheap number is an UPPER BOUND: slots with a type but no value
        #     derive nothing and are correctly absent (10 of 304,933 on
        #     `<space>`). Blocking a live space over that would be a
        #     regression, and failing closed is only safe when the number is
        #     exact.
        #
        # So it reports, at ERROR when there is a real gap, and the expensive
        # exact count runs ONLY when the cheap one has something to explain.
        # DELIBERATELY NEVER POPULATED — see the note where the suspected
        # shortfall is logged. Kept so the two decision points below read
        # `slot_gaps.get(space_id, 0)` and are ready for an EXACT number, rather
        # than being rewired when one exists.
        slot_gaps: dict = {}
        _shortfall_probe = "entity_slot_sort_row_shortfall"
        for space_id in timed_spaces("slot_split", space_ids):
            if probe_backed_off(_shortfall_probe, space_id):
                continue
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        # GATED ON WRITES (`issues/343`). The gate below, "run
                        # the exact split only when the cheap count is nonzero",
                        # can never close: value-less, entity and orphaned slots
                        # are CORRECTLY absent from the table, so the cheap count
                        # is permanently > 0 on any real space (927 on the main
                        # production space). The exact split and the slot-seeded
                        # repair therefore ran every ~15-minute cycle on every KG
                        # space, changed or not: 15-85 s each, 51 % of
                        # production's DB time in a quiet hour (2026-11-15).
                        #
                        # `continue` is safe here, unlike at the coverage probe
                        # below: this block maintains nothing the read path
                        # consults (`slot_gaps` is never populated), so a skipped
                        # cycle only skips an answer that cannot have changed.
                        if not await probe_data_changed(
                                conn, space_id, _shortfall_probe):
                            continue
                        # Outstanding until this pass completes: a pass that
                        # fails or times out part-way must run again, and the
                        # quad watermark it was gated on has already moved.
                        mark_probe_converged(space_id, _shortfall_probe, False)
                        # The repair writes `entity_slot_sort`, not the quads, so
                        # the watermark cannot see it. A repair that added rows
                        # stays unconverged, and the next cycle re-checks it
                        # (and repairs more if the repair is bounded).
                        converged = True
                        sf = await entity_slot_sort_row_shortfall(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        if sf["shortfall"]:
                            # The cheap count said something is missing; the
                            # exact split, every count in ONE snapshot
                            # (`issues/277`). Taken as separate statements
                            # during a mass delete, they drifted and claimed a
                            # gap of tens of slots where there was none.
                            gap = await entity_slot_sort_gap(
                                conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                            real = gap["real"]
                            if real > 0:
                                logger.warning(
                                    "entity_slot_sort SUSPECTED SHORTFALL: %s "
                                    "has %d of %d slots; of the %d missing, %d "
                                    "have no value and %d are entity slots "
                                    "(both correctly absent), so up to %d rows "
                                    "may be absent. AN UPPER BOUND, not a gap: "
                                    "a slot unreachable from an entity is also "
                                    "absent CORRECTLY. Confirm with "
                                    "entity_slot_sort_drift before treating it "
                                    "as real. See issues/194, 277.",
                                    space_id, gap["table_rows"],
                                    gap["quad_slots"], gap["shortfall"],
                                    gap["no_value"], gap["entity_slots"], real)
                                # AND REPAIR IT. An alarm with no repair is what
                                # `entity_prop_sort` had: correct, permanent and
                                # unactionable. The per-ENTITY batch below
                                # cannot close this gap — it seeds on entities
                                # with no rows at all — so the slot-seeded form
                                # is the only thing that can.
                                # DELIBERATELY DOES NOT BLOCK. An earlier
                                # revision took a whole-space block here, on the
                                # principle that a block-list serves on absence
                                # so a detected shortfall must gate. The
                                # principle is right; this number does not meet
                                # it, because it is SUSPECTED and not DETECTED.
                                #
                                # `shortfall - valueless` assumes the only
                                # legitimate reason a slot is absent is having
                                # no value. It is not. A slot not reachable from
                                # an entity derives nothing, and so does one
                                # whose value lane the table does not split on.
                                # Measured on production `<space>`: 927 slots
                                # absent, 99 of them value-less, so this
                                # arithmetic claims 828 — while the per-entity
                                # coverage probe, which IS exact for its own
                                # question, reports all 5 types and all 84,629
                                # entities complete. Blocking on 828 would have
                                # turned the sort AND filter fast paths off for
                                # the main production space over 0.03% of rows
                                # that are probably all legitimate.
                                #
                                # Failing closed is only safe on an EXACT
                                # number. The exact one is the derivation
                                # itself (`entity_slot_sort_drift`), which is
                                # the O(graph) walk `issues/151` removed from
                                # this loop. So this reports and repairs, and
                                # gating waits for a number that can carry it.
                                fix = await backfill_entity_slot_sort_missing_slots(
                                    conn, space_id,
                                    timeout=PROBE_CLIENT_TIMEOUT_S)
                                if fix["rows"]:
                                    converged = False
                                    logger.info(
                                        "entity_slot_sort: repaired %s — %d "
                                        "absent slots via %d entities, %d rows.",
                                        space_id, fix["slots"],
                                        fix["entities"], fix["rows"])
                                if fix["unattributed"]:
                                    # Absent, carrying a sortable value, and on
                                    # a path where the QUADS hold an edge the
                                    # edge table lacks: the edge table is short,
                                    # and only a resync rebuilds it.
                                    logger.error(
                                        "entity_slot_sort: %s has %d absent "
                                        "slots with a value whose path holds "
                                        "an edge the edge table lacks (the "
                                        "edge table is short); "
                                        "resync_all_auxiliary_tables rebuilds "
                                        "it. See issues/194, 277.",
                                        space_id, fix["unattributed"])
                                if fix["orphaned"]:
                                    # NOT A FAULT. No entity owns these and the
                                    # edge table is complete along their path,
                                    # so they are correctly absent. This used
                                    # to be the ERROR above, every cycle, on
                                    # five local spaces where all 93 such
                                    # slots were orphans (`issues/277`); the
                                    # edge check reports them as UNREACHABLE
                                    # OBJECTS already.
                                    logger.debug(
                                        "entity_slot_sort: %s has %d absent "
                                        "slots no entity owns — correctly "
                                        "absent.", space_id, fix["orphaned"])
                            else:
                                logger.debug(
                                    "entity_slot_sort: %s short by %d, all "
                                    "value-less and correctly absent.",
                                    space_id, sf["shortfall"])
                        mark_probe_converged(space_id, _shortfall_probe,
                                             converged)
            except asyncpg.UndefinedTableError:
                continue
            except Exception as exc:
                log_probe_failure(_shortfall_probe, space_id, exc)
                continue
            clear_probe_backoff(_shortfall_probe, space_id)

        worst = None          # (shortfall, space_id, gap)
        for space_id in timed_spaces("slot_coverage", space_ids):
            try:
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        # GATED ON WRITES (`issues/143` rec 1) — and ONLY this
                        # probe, not the whole iteration.
                        #
                        # 30,833 calls at 2,852 ms = 24.4 hours on production,
                        # on `testspace`, whose quad write watermark is ZERO.
                        #
                        # `continue` would be wrong here: the block below
                        # maintains `slot_sort_coverage` — the marker the READ
                        # path's fast gate consults — and releases a whole-space
                        # block. Skipping that does not waste time, it leaves the
                        # fast path off (`issues/167`: two spaces sat blocked
                        # over complete tables until someone ran the DELETE by
                        # hand). It is also 13x cheaper: `entity_slot_sort_all_types`
                        # measures 220 ms against this probe's 2,852 ms, so
                        # gating the expensive half and leaving the marker to run
                        # every cycle costs almost nothing and keeps the gate's
                        # failure mode as "wasted work" rather than "wrong page".
                        if await probe_data_changed(
                                conn, space_id, "entity_slot_sort_coverage"):
                            gaps = await entity_slot_sort_coverage(
                                conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                            # A gap is outstanding work: the backfill this step
                            # drives only ADDs, so a large one takes many passes
                            # and a write-only gate would strand it half-filled
                            # (`issues/149`).
                            mark_probe_converged(
                                space_id, "entity_slot_sort_coverage", not gaps)
                        else:
                            gaps = []
            except asyncpg.UndefinedTableError:
                continue  # space predates the table, or is not a KG space
            except Exception as exc:
                log_probe_failure("entity_slot_sort_coverage", space_id, exc)
                continue

            # Record what the table covers, per entity type, for the FILTER path
            # (`issues/161`). `fast_slot_filter` cannot compute this inline —
            # measured 5,677ms for the table side against 31ms for the quad side
            # — so the marker is maintained here, where both numbers are already
            # being produced.
            #
            # From `entity_slot_sort_all_types`, not from `gaps`: `gaps` carries
            # `HAVING in_table < of_type` and is EMPTY when everything is
            # covered, so it can only ever record incompleteness. A marker that
            # can never be set to complete would switch the fast path off
            # permanently.
            try:
                from ..db.sparql_sql.sync_entity_slot_sort import (
                    entity_slot_sort_all_types)
                from ..db.sparql_sql.fast_slot_filter import (
                    record_slot_sort_coverage, slot_sort_alarms,
                    release_whole_space_block_if_complete)
                async with self._pool.acquire() as conn:
                    async with maintenance_timeouts(conn):
                        covs = await entity_slot_sort_all_types(
                            conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
                        # ALARMS FIRST. `record_slot_sort_coverage` takes a
                        # block for every short type, so running this after it
                        # would erase the evidence for the alarm that matters:
                        # a shortfall found with NO block already held
                        # (`issues/167`).
                        alarms = await slot_sort_alarms(conn, space_id, covs)
                        for cov in covs:
                            await record_slot_sort_coverage(
                                conn, space_id, cov["entity_type_uuid"],
                                cov["in_table"], cov["of_type"],
                                slot_shortfall=slot_gaps.get(space_id, 0))
                        # AND CLEAR A WHOLE-SPACE BLOCK IF THE SWEEP IS CLEAN.
                        #
                        # This loop is the only caller that measures EVERY type
                        # in a space, so it is the only one entitled to release
                        # the space-wide block — the per-type release above
                        # cannot, because no single type knows it is the last.
                        # Without this a space seeded with a block at upgrade
                        # keeps the fast path off for every type FOREVER, which
                        # is how two spaces on a clean deploy sat blocked over
                        # complete tables until someone ran the DELETE by hand.
                        if await release_whole_space_block_if_complete(
                                conn, space_id, covs,
                                slot_shortfall=slot_gaps.get(space_id, 0)):
                            logger.info(
                                "entity_slot_sort: released the WHOLE-SPACE "
                                "block on %s — all %d type(s) measured "
                                "complete, so the FILTER fast path is back on.",
                                space_id, len(covs))
                for a in alarms:
                    if a["kind"] == "undeclared_shortfall":
                        # A BUG IN THE CODE, not a problem with the data.
                        # Something made the table incomplete without declaring
                        # it, so queries were served from a short table until
                        # this probe ran. Under the old allow-list that was
                        # merely slow; under a block-list it is a wrong answer.
                        # ERROR, because the fix is a missing block in some
                        # write path and nothing else will report it.
                        logger.error(
                            "entity_slot_sort UNDECLARED SHORTFALL: %s type %s "
                            "has %d of %d rows and NO block was held. A write "
                            "path made this table incomplete without taking "
                            "one — queries were served from it. See "
                            "issues/167.",
                            a["space_id"], a["entity_type_uuid"],
                            a["in_table"], a["of_type"])
                    else:
                        logger.warning(
                            "entity_slot_sort STALE BLOCK: %s type %s held "
                            "since %s (%s). The fast path stays OFF until it "
                            "clears; the repair is not converging, or nothing "
                            "is working on it.",
                            a["space_id"], a["entity_type_uuid"],
                            a["since"], a["reason"])
            except Exception as exc:
                # Not silent, at WARNING. Failing to record is SAFE — an unset
                # marker makes the filter path decline, which is slow and
                # correct — but it is not benign: the shape it serves measured
                # 13.9s against 46.9ms, so a marker that never gets written is a
                # permanent performance cliff with no other symptom. DEBUG would
                # hide it, production runs at INFO, and that is exactly how
                # `issues/144` hid a dead repair path for months.
                logger.warning("slot_sort_coverage not recorded for %s: %s — "
                               "the slot-value filter path stays off for this "
                               "space until it is", space_id, exc)

            for gap in gaps:
                short = gap["of_type"] - gap["in_table"]
                if (gap["ratio"] >= ENTITY_COVERAGE_MIN_RATIO
                        or short < ENTITY_COVERAGE_MIN_SHORTFALL):
                    continue
                logger.warning(
                    "entity_slot_sort coverage: %s type %s has %d of %d "
                    "entities (%.2f%%) — queries sorting this type "
                    "cannot use the derived table"
                    " and will do a full frame walk (issues/149)",
                    space_id, gap["entity_type"], gap["in_table"],
                    gap["of_type"], gap["ratio"] * 100)
                if worst is None or short > worst[0]:
                    worst = (short, space_id, gap)

        if worst is None:
            return None
        shortfall, space_id, gap = worst

        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "entity_slot_sort_backfill", process_subtype=space_id,
                instance_id=self._instance_id, status="running")
            await self._tracker.mark_running(process_id, self._instance_id)
        try:
            async with self._pool.acquire() as conn:
                async with maintenance_timeouts(conn):
                    selected, inserted = await backfill_entity_slot_sort_batch(
                        conn, space_id, gap["entity_type_uuid"],
                        timeout=PROBE_CLIENT_TIMEOUT_S)
        except Exception as exc:
            logger.warning(
                "entity_slot_sort batch failed for %s type %s: %s — the table "
                "stays short until the next cycle",
                space_id, gap["entity_type"], exc, exc_info=True)
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(exc))
            return {"space_id": space_id, "failed": f"{type(exc).__name__}: {exc}"}

        # SELECTED BUT NOTHING INSERTED means these entities derive no rows at
        # all -- no frames, or slots with types but no VALUES (both joins in the
        # outer SELECT are INNER). They stay absent, so the same batch is picked
        # again next cycle, forever. Say so once rather than spinning silently.
        if selected and not inserted:
            # ASK BEFORE ASSERTING. This used to state three things as settled
            # fact — no chain exists, it will repeat forever, and it is data
            # rather than a failure — and two of them can be false at once
            # (`issues/159`).
            #
            # The walk goes entity -> frame -> slot through `{space}_edge`, so
            # an unbuilt edge table derives nothing from entities that are
            # perfectly well formed. Measured on `lead_nurture_100k` during its
            # bulk import: six cycles of "0 rows derived", then 100,000 of
            # 100,000 entities and 4,064,500 rows once the import finished.
            # "Can never" was wrong by 4 million rows, at WARNING, in the log
            # someone reads to decide whether the backfill is broken.
            # ITS OWN CONNECTION. The `conn` above left scope when the
            # `async with pool.acquire()` block closed at the batch call, and
            # reusing it here is precisely the released-connection bug this
            # module already had once — "cannot call Connection.fetchval():
            # connection has been released back to the pool", which took out
            # every remaining step of the cycle behind one `except`. Pinned by
            # `tests/unit/test_maintenance_edge_integrity_conn.py`.
            from ..db.sparql_sql.sync_edge_table import edge_table_unbuilt
            try:
                async with self._pool.acquire() as probe_conn:
                    _unbuilt = await edge_table_unbuilt(
                        probe_conn, space_id, timeout=PROBE_CLIENT_TIMEOUT_S)
            except Exception as exc:
                # Cannot tell -> fall through to the original message rather
                # than let a diagnostic probe break the backfill reporting it.
                #
                # REPORTED, not swallowed. This was `logger.debug` for one
                # commit and `test_no_REPAIR_step_swallows_a_failure_silently`
                # caught it: production runs at INFO, so DEBUG is invisible,
                # which is exactly how `issues/144` hid a dead repair path
                # behind a comment about a benign cause. Skipping quietly and
                # skipping KNOWINGLY are different things.
                log_probe_failure("edge_table_unbuilt", space_id, exc)
                _unbuilt = False
            if _unbuilt:
                logger.info(
                    "entity_slot_sort: %s type %s — %d entities selected, 0 "
                    "rows derived, because the EDGE TABLE IS NOT BUILT YET "
                    "(empty while the quads are not). The walk needs it, so "
                    "this is a precondition and not a data shape: it resolves "
                    "when the import or resync finishes. See issues/159.",
                    space_id, gap["entity_type"], selected)
            else:
                logger.warning(
                    "entity_slot_sort: %s type %s — %d entities selected, 0 "
                    "rows derived. They have no frame/slot/value chain to "
                    "walk, so they will be re-selected every cycle and "
                    "coverage can never reach 100%% for this type. The edge "
                    "table IS built, so this is a DATA shape rather than a "
                    "backfill failure (issues/151, discriminated per "
                    "issues/159)",
                    space_id, gap["entity_type"], selected)

        logger.info(
            "entity_slot_sort backfill: %s type %s +%d rows from %d entities "
            "(%d still short)",
            space_id, gap["entity_type"], inserted, selected, shortfall)
        result = {"space_id": space_id, "entity_type": gap["entity_type"],
                  "selected": selected, "rows_added": inserted,
                  "shortfall": shortfall}
        if self._tracker and process_id:
            await self._tracker.mark_completed(process_id, result_details=result)
        return result

    async def _run_stats_rebuild(self, space_id: str) -> Dict:
        """Rebuild rdf_pred_stats and rdf_stats for a space."""
        from ..ops.database_op import StatsRebuildOp

        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "stats_rebuild", process_subtype=space_id, instance_id=self._instance_id, status="running"
            )
            await self._tracker.mark_running(process_id, self._instance_id)

        try:
            conn = await self._pool.acquire()
            try:
                # THE HIGHEST-CONSEQUENCE ONE. This is the full stats resync --
                # the thing that repairs a corrupt rdf_stats -- and on production
                # its aggregate alone measured 25,768 ms (`CREATE TEMP TABLE
                # _new_stats ... GROUP BY`), with the pred aggregate and the
                # re-insert on top. On the read path's 60s fence that is close,
                # and on a larger space it simply cannot finish: the transaction
                # rolls back (safe, by design) and the stats stay corrupt
                # FOREVER, because the only thing that repairs them is the thing
                # timing out. That is `issues/139`'s shape.
                async with maintenance_timeouts(conn):
                    op = StatsRebuildOp(space_id, conn=conn)
                    op_result = await op.execute()
            finally:
                await self._pool.release(conn)

            result = {"space_id": space_id, "status": op_result.status.value, "message": op_result.message}
            if self._tracker and process_id:
                if op_result.is_success():
                    await self._tracker.mark_completed(process_id, result_details=result)
                else:
                    await self._tracker.mark_failed(process_id, op_result.message)
            return result

        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("Stats rebuild failed for space %s: %s", space_id, e)
            return {"space_id": space_id, "error": str(e)}

    # ------------------------------------------------------------------
    # Sync / async table operation helpers
    # ------------------------------------------------------------------

    def _make_sync_connection(self):
        """Create a short-lived psycopg sync connection with autocommit.

        Used by thread-offloaded helpers so ANALYZE / VACUUM never touch the
        asyncpg pool or the event loop.
        """
        cfg = self._pg_config
        assert cfg is not None, "_make_sync_connection requires postgresql_config"
        return connect_maintenance_sync(cfg)

    #: Per-table need query. The space-level pick decides WHICH space; this
    #: decides which of its tables actually have work (`issues/236`).
    _TABLE_NEED_SQL = """
        SELECT relname, n_mod_since_analyze, n_dead_tup, n_live_tup,
               GREATEST(COALESCE(last_analyze,     'epoch'::timestamptz),
                        COALESCE(last_autoanalyze, 'epoch'::timestamptz))
                   > 'epoch'::timestamptz AS ever_analyzed,
               GREATEST(COALESCE(last_vacuum,     'epoch'::timestamptz),
                        COALESCE(last_autovacuum, 'epoch'::timestamptz))
                   > 'epoch'::timestamptz AS ever_vacuumed
        FROM pg_stat_user_tables WHERE relname = ANY(%s)
    """

    @staticmethod
    def _needs(command: str, row) -> bool:
        """Does this one table have work for *command*?

        Same rule as the space-level gate: real need, or never done at all.
        """
        if command == "ANALYZE":
            return ((row["n_mod_since_analyze"] or 0) >= analyze_floor(_live_rows(row))
                    or not row["ever_analyzed"])
        return ((row["n_dead_tup"] or 0) >= vacuum_floor(_live_rows(row))
                or not row["ever_vacuumed"])

    async def _tables_needing(self, command: str, space_id: str) -> List[str]:
        """Filter a space's tables down to those with work for *command*.

        WHY A SECOND GATE (`issues/236`). The pick is per SPACE and the action
        was per SPACE too — all seven tables, unconditionally. So 10,000
        modifications in `{space}_datatype` (40 rows on production) dragged
        `{space}_rdf_quad` (24 GB) and `{space}_term` (3.7 GB) through a full
        pass with nothing to do. The space-level gate alone cannot fix that: a
        space with real churn is correctly picked, and then still does every
        table. Production had `<space>_rdf_quad` at `n_mod_since_analyze = 0`
        being ANALYZEd every ~25 minutes for exactly this reason.

        A table absent from `pg_stat_user_tables` is treated as NEEDING the
        operation — it is a table the stats view has not seen, and skipping on
        missing information is how a gap becomes permanent.

        One catalog read of seven rows per cycle, against passes costing 8-25s
        each.
        """
        tables = self._space_tables(space_id)
        try:
            if self._pg_config:
                rows = await asyncio.to_thread(self._sync_fetch_table_need, tables)
            else:
                rows = await self._async_fetch_table_need(tables)
        except Exception as e:
            # The gate's own failure must not stop maintenance; fall back to the
            # old behaviour rather than silently doing nothing.
            logger.warning("%s need-probe failed for %s (%s) — running all tables",
                           command, space_id, e)
            return tables

        seen = {r["relname"]: r for r in rows}
        needed = [t for t in tables
                  if t not in seen or self._needs(command, seen[t])]
        skipped = len(tables) - len(needed)
        if skipped:
            logger.info("MaintenanceJob: %s %s — %d/%d tables have work, %d skipped",
                        command, space_id, len(needed), len(tables), skipped)
        return needed

    def _sync_fetch_table_need(self, tables: List[str]):
        import psycopg.rows
        conn = self._make_sync_connection()
        try:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(self._TABLE_NEED_SQL, (tables,))
                return cur.fetchall()
        finally:
            conn.close()

    async def _async_fetch_table_need(self, tables: List[str]):
        async with self._pool.acquire() as conn:
            return await conn.fetch(
                self._TABLE_NEED_SQL.replace("%s", "$1"), tables)

    _SQL_COMMANDS = {"ANALYZE": "ANALYZE", "VACUUM": "VACUUM"}

    def _sync_run_tables(self, command: str, tables: List[str]) -> int:
        """Run *command* (ANALYZE | VACUUM) on each table via psycopg sync.

        Runs in a background thread — safe to call via asyncio.to_thread().
        """
        from psycopg import sql as psql
        verb = self._SQL_COMMANDS.get(command)
        if verb is None:
            raise ValueError(f"Unsupported maintenance command: {command}")
        conn = self._make_sync_connection()
        completed = 0
        try:
            for table in tables:
                try:
                    stmt = psql.SQL("ANALYZE {}") if verb == "ANALYZE" else psql.SQL("VACUUM {}")
                    conn.execute(stmt.format(psql.Identifier(table)))
                    completed += 1
                except Exception as e:
                    logger.warning("%s %s failed: %s", command, table, e)
        finally:
            conn.close()
        return completed

    async def _async_run_tables(self, command: str, tables: List[str]) -> int:
        """Fallback: run *command* on each table via the asyncpg pool.

        Used when no *postgresql_config* was provided.  Inserts explicit
        ``asyncio.sleep(0)`` between operations to yield the event loop.
        """
        conn = await self._pool.acquire()
        completed = 0
        try:
          # The SYNC path gets these fences at connect via
          # `connect_maintenance_sync`; this async fallback had neither. ANALYZE
          # on the big quad table measured 50,224 ms on production against the
          # read path's 60s -- under it, but only just, and `issues/136` is the
          # record of what happens when a maintenance operation is run inside a
          # read-shaped fence: 91% of VACUUMs cancelled while the job logged
          # "VACUUM complete" each time.
          async with maintenance_timeouts(conn):
            for table in tables:
                try:
                    await conn.execute(f"{command} {table}",
                                       timeout=PROBE_CLIENT_TIMEOUT_S)
                    completed += 1
                except Exception as e:
                    logger.warning("%s %s failed: %s", command, table, e)
                await asyncio.sleep(0)  # yield to event loop between tables
        finally:
            await self._pool.release(conn)
        return completed

    # ------------------------------------------------------------------
    # Vector index REINDEX
    # ------------------------------------------------------------------

    async def _run_vector_reindex(self, space_ids: List[str], *, force: bool = False) -> Optional[Dict]:
        """Check vector index HNSW bloat and REINDEX CONCURRENTLY if needed.

        Runs at most ONE reindex operation per cycle (to limit I/O impact).
        Uses REINDEX INDEX CONCURRENTLY which doesn't block queries.

        Args:
            space_ids: List of space IDs to check.
            force: If True, skip cooldown/threshold checks.

        Returns:
            Result dict or None if nothing was reindexed.
        """
        best_index: Optional[str] = None
        best_space: Optional[str] = None
        best_score: float = -1.0

        try:
            if self._pg_config:
                candidates = await asyncio.to_thread(
                    self._sync_find_vector_reindex_candidates, space_ids, force
                )
            else:
                candidates = await self._async_find_vector_reindex_candidates(space_ids, force)
        except Exception as e:
            logger.debug("Vector reindex candidate scan failed: %s", e)
            return None

        if not candidates:
            return None

        # Pick the worst (highest score)
        for cand in candidates:
            if cand["score"] > best_score:
                best_score = cand["score"]
                best_space = cand["space_id"]
                best_index = cand["index_name"]

        if best_index is None or best_space is None:
            return None

        logger.info(
            "MaintenanceJob: VECTOR REINDEX pick → %s/%s (score=%.2f)",
            best_space, best_index, best_score,
        )

        # Execute REINDEX INDEX CONCURRENTLY
        process_id = None
        if self._tracker:
            process_id = await self._tracker.create_process(
                "vector_reindex", process_subtype=f"{best_space}/{best_index}",
                instance_id=self._instance_id, status="running",
            )
            await self._tracker.mark_running(process_id, self._instance_id)

        hnsw_index_name = f"idx_{space_prefix(best_space)}_vec_{best_index}_hnsw"
        try:
            if self._pg_config:
                await asyncio.to_thread(self._sync_reindex_concurrently, hnsw_index_name)
            else:
                await self._async_reindex_concurrently(hnsw_index_name)

            result = {
                "space_id": best_space,
                "index_name": best_index,
                "hnsw_index": hnsw_index_name,
                "status": "reindexed",
            }
            if self._tracker and process_id:
                await self._tracker.mark_completed(process_id, result_details=result)
            logger.info("VECTOR REINDEX complete: %s", hnsw_index_name)
            return result

        except Exception as e:
            if self._tracker and process_id:
                await self._tracker.mark_failed(process_id, str(e))
            logger.error("VECTOR REINDEX failed for %s: %s", hnsw_index_name, e)
            return {"space_id": best_space, "index_name": best_index, "error": str(e)}

    def _sync_find_vector_reindex_candidates(
        self, space_ids: List[str], force: bool,
    ) -> List[Dict]:
        """Thread-safe: scan pg_stat_user_tables for vector tables needing reindex."""
        import psycopg
        import psycopg.rows
        conn = self._make_sync_connection()
        try:
            return self._scan_vector_candidates(conn, space_ids, force, sync=True)
        finally:
            conn.close()

    async def _async_find_vector_reindex_candidates(
        self, space_ids: List[str], force: bool,
    ) -> List[Dict]:
        """asyncpg-based vector reindex candidate scan."""
        async with self._pool.acquire() as conn:
            return await self._scan_vector_candidates_async(conn, space_ids, force)

    def _scan_vector_candidates(
        self, conn, space_ids: List[str], force: bool, sync: bool = True,
    ) -> List[Dict]:
        """Scan for vector table candidates using psycopg sync connection."""
        import psycopg.rows
        candidates = []
        # Build LIKE patterns for vector tables
        patterns = [f"{space_prefix(sid)}_vec_%" for sid in space_ids]
        if not patterns:
            return candidates

        # Query pg_stat for all matching vector tables
        pattern_clauses = " OR ".join(["relname LIKE %s" for _ in patterns])
        query = f"""
            SELECT relname, n_live_tup, n_dead_tup, last_vacuum, last_autovacuum
            FROM pg_stat_user_tables
            WHERE {pattern_clauses}
        """
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(query, patterns)
            rows = cur.fetchall()

        now = datetime.now(timezone.utc)
        for row in rows:
            cand = self._evaluate_vector_candidate(row, space_ids, now, force)
            if cand:
                candidates.append(cand)
        return candidates

    async def _scan_vector_candidates_async(
        self, conn, space_ids: List[str], force: bool,
    ) -> List[Dict]:
        """Scan for vector table candidates using asyncpg connection."""
        candidates = []
        patterns = [f"{space_prefix(sid)}_vec_%" for sid in space_ids]
        if not patterns:
            return candidates

        # Build query with OR clauses
        conditions = []
        args = []
        for i, pat in enumerate(patterns, 1):
            conditions.append(f"relname LIKE ${i}")
            args.append(pat)

        query = f"""
            SELECT relname, n_live_tup, n_dead_tup, last_vacuum, last_autovacuum
            FROM pg_stat_user_tables
            WHERE {" OR ".join(conditions)}
        """
        rows = await conn.fetch(query, *args)

        now = datetime.now(timezone.utc)
        for row in rows:
            cand = self._evaluate_vector_candidate(dict(row), space_ids, now, force)
            if cand:
                candidates.append(cand)
        return candidates

    @staticmethod
    def _evaluate_vector_candidate(
        row: Dict, space_ids: List[str], now: datetime, force: bool,
    ) -> Optional[Dict]:
        """Evaluate a single vector table row for REINDEX eligibility."""
        relname = row["relname"]
        n_live = row["n_live_tup"] or 0
        n_dead = row["n_dead_tup"] or 0

        # Determine space_id and index_name from table name: {space_id}_vec_{index_name}
        # Find which space_id prefix matches
        space_id = None
        index_name = None
        for sid in space_ids:
            prefix = f"{space_prefix(sid)}_vec_"
            if relname.startswith(prefix):
                space_id = sid
                index_name = relname[len(prefix):]
                break
        if not space_id or not index_name:
            return None

        # Skip if table is too small or no significant dead tuples
        if not force:
            if n_dead < VECTOR_REINDEX_MIN_DEAD:
                return None
            if n_live > 0 and (n_dead / n_live) < VECTOR_REINDEX_DEAD_RATIO:
                return None

            # Cooldown: skip if recently vacuumed (proxy for recently reindexed)
            last_v = row.get("last_vacuum") or row.get("last_autovacuum")
            if last_v is not None:
                hours_since = (now - last_v).total_seconds() / 3600.0
                if hours_since < VECTOR_REINDEX_COOLDOWN_HOURS:
                    return None

        # Score: dead tuple ratio weighted by absolute count
        ratio = (n_dead / max(n_live, 1))
        score = n_dead * ratio

        return {
            "space_id": space_id,
            "index_name": index_name,
            "table": relname,
            "n_live": n_live,
            "n_dead": n_dead,
            "score": score,
        }

    def _sync_reindex_concurrently(self, index_name: str) -> None:
        """Run REINDEX INDEX CONCURRENTLY via psycopg sync (thread-safe)."""
        from psycopg import sql as psql
        conn = self._make_sync_connection()
        try:
            conn.execute(
                psql.SQL("REINDEX INDEX CONCURRENTLY {}").format(psql.Identifier(index_name))
            )
        finally:
            conn.close()

    async def _async_reindex_concurrently(self, index_name: str) -> None:
        """Run REINDEX INDEX CONCURRENTLY via asyncpg (fallback)."""
        conn = await self._pool.acquire()
        try:
            # REINDEX CONCURRENTLY on a large index runs for minutes and takes
            # locks; the read path's 60s/10s fences guarantee it never finishes.
            async with maintenance_timeouts(conn):
                await conn.execute(
                    f"REINDEX INDEX CONCURRENTLY {index_name}",
                    timeout=PROBE_CLIENT_TIMEOUT_S)
        finally:
            await self._pool.release(conn)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def _should_cleanup(self) -> bool:
        """Return True if we should run process record cleanup this cycle."""
        now = time.monotonic()
        if self._last_cleanup is None or (now - self._last_cleanup) > _SECONDS_PER_DAY:
            return True
        return False

    async def _run_cleanup(self) -> bool:
        """Delete old process records."""
        try:
            if self._tracker:
                deleted = await self._tracker.cleanup_old_processes(CLEANUP_RETENTION_DAYS)
                self._last_cleanup = time.monotonic()
                logger.info("Process cleanup: deleted %d old records", deleted)
                return True
        except Exception as e:
            logger.error("Process cleanup failed: %s", e)
        return False

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _space_tables(space_id: str) -> List[str]:
        """Return the list of tables for a space (sparql_sql backend)."""
        return [
            f"{space_prefix(space_id)}_term",
            f"{space_prefix(space_id)}_rdf_quad",
            f"{space_prefix(space_id)}_datatype",
            f"{space_prefix(space_id)}_rdf_pred_stats",
            f"{space_prefix(space_id)}_rdf_stats",
            f"{space_prefix(space_id)}_edge",
            f"{space_prefix(space_id)}_frame_slot",
        ]
