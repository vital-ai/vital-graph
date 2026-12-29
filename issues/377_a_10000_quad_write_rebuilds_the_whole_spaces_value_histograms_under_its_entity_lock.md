# 377 — A 10,000-quad write rebuilds the whole space's value histograms under its entity lock

## Status: FIXED 2026-12-23, unit- and integration-tested on the vg test stack; released in 0.0.52. The same release makes the insert itself cheaper ("Follow-on in the same release" below)

## What

`add_rdf_quads_batch_bulk` rebuilt the value histograms (`resync_value_stats`)
for the WHOLE space whenever one batch held `REBUILD_MIN_QUADS` (10,000) quads
or more (`c08abec8`, 2026-08-15). The gate was meant to catch a bulk load, but
it looked only at the batch, never at the space it was going into.

A client writes one entity graph of just over 10,000 quads per decision (after
server-property stamping) into a space of tens of millions of quads. Every one
of those writes:

- scanned the whole space to rebuild every histogram;
- did it inside the write's own transaction, while `upsert_objects_atomic`
  held the entity lock;
- held row locks on the histogram table until the write committed, so two
  concurrent decision writes blocked each other's rebuild.

The client times out and retries. The retry waited on the first
write's entity lock and failed with `upsert_objects_atomic LOCK TIMEOUT after
10s`, while the first write landed later. The client read that as "not stored"
and re-ran its upstream decision, leaving an orphaned decision graph each time.

## Evidence (a deployment's logs)

- The `BULK insert` log line's `histograms=` phase was most of a large write's
  time, and on some writes ran into the pool's 60 s `command_timeout`. Those
  rebuilds were rolled back to their savepoint and changed nothing.
- The skip warning was empty in that case, because asyncpg's client-side
  timeout is a `TimeoutError` with no message.
- Without the histogram phase, nearly all of those writes would have finished
  inside the client's timeout.
- Other rebuilds failed on `lock_timeout`, because another write's rebuild held
  the rows.
- Writes under 10,000 quads never rebuild.

## Fix

`write_rebuilds_histograms` (`vitalgraph/db/sparql_sql/sync_value_stats.py`):
a write rebuilds inline only if it is at least `REBUILD_MIN_QUADS` AND grows
the space by at least `WRITE_REBUILD_MIN_GROWTH` (0.50, the same as the
maintenance job's `VALUE_STATS_DRIFT_THRESHOLD`).

- **How the space size is read:** `quad_rows_estimate` takes it from
  `pg_class.reltuples`. It sums the partitions of a partitioned quad table,
  because the parent's own value is -1.
- **When the estimate is unknown:** a table never analysed counts as new, so the
  write rebuilds (the old behaviour). A failed probe, run under a savepoint,
  skips the rebuild.
- **Smaller writes:** they leave the histograms to `apply_freshness` (scaling at
  read time) and to `_run_value_stats_refresh`, which already rebuilds the
  worst-drifted space each maintenance cycle.

The skip warning now logs `describe_exception(exc)`, so a timeout names itself.

Tests:

- `tests/unit/test_write_rebuilds_histograms_gate.py` covers the gate.
- `tests/integration/test_bulk_load_value_stats.py::test_a_large_write_into_a_much_larger_space_does_not_rebuild`
  writes 10,002 quads into an analysed 40,000-quad space. It fails under the old
  gate and passes now. The existing tests, that an empty-space bulk load builds
  the histograms and a small write doesn't, still pass.

## Not fixed here: the cost of the insert itself

Full investigation and options: `planning/planning_performance/uw_write_random_key_locality_plan.md`.

With the rebuild gone, a decision write is still mostly the term and quad
insert, plus the derived-table syncs.

**What the catalog and statement statistics show:**
- The quad table carries 6 btrees and the term table 4 indexes, and each derived
  table has 7-11. Together they are far larger than the instance's shared
  buffers, which every space shares.
- Each inserted quad and term row costs about one or more disk reads and full-page
  images, and several KB of WAL. That accounts for nearly all of the write's WAL.
- Per-quad cost is flat across batch sizes, so nothing is superlinear.

**Inferred:** the keys are hash UUIDs, so each new row lands on a cold leaf
page of every index. That costs a disk read, and a full-page image on the first
touch after a checkpoint. The WAL is a symptom of that, not a separate cost.

Candidates, not done:

1. **Fewer quads per write (client side).** Cost is linear, so this is the
   biggest lever.
2. **The trigram GIN index on `term.term_text`.** It is large and maintained on
   every text term. Low use on one deployment doesn't make it unneeded: VitalGraph is
   general purpose. Any change has to keep every expressible text search on an
   index path, or record the slower path as a decision.
3. **`idx_quad_subj`.** It duplicates the leading column of `rdf_quad_pkey`.
   Dropping it saves about 1/7 of the quad index maintenance, but it serves
   a great many scans as a much smaller index. A drop needs every generated query
   shape that uses it shown to keep a covering index, with plans checked.
4. **Structural options.** UUID locality for one write's new subjects, or fewer
   secondary indexes on the derived tables.

Side finding: the BULK insert log's `fe_sync (N)` count was always 0, because
`fe_inserted` was never assigned. Fixed in the follow-on below.

## Follow-on in the same release: a cheaper insert, and maintenance out of its way

Three code-only changes, tested on the vg test stack 2026-12-25 to 2026-12-27.
None needs a schema change or a pre-deploy step.

1. **Skip the lookups a new subject cannot need.** The term insert now returns
   the terms it created (`RETURNING term_uuid`). A subject whose term this write
   created is new to the space, so its derived-table syncs skip the
   existing-row probes and pre-deletes, and its edge rows are built from the
   write's own quads instead of being re-read from `rdf_quad`. "New" is decided
   by the database, never assumed: an edge may be written before its target,
   and a URI may be reused under another entity or graph. Either case takes the
   full path. Tests: `tests/unit/sparql_sql/test_new_subject_sync_helpers.py`
   and `tests/integration/test_new_subject_syncs_match_a_rebuild.py`, which
   compare every derived table with a full rebuild.
2. **Prefetch the index pages before the write** (`write_prefetch.py`). Before
   the write's transaction and entity lock, first-match probes over the
   write's own keys read the pages each quad and term index will need, in
   parallel on a small pool of its own (`VG_WRITE_PREFETCH_POOL`, default 4,
   opened on first use, idle connections closed after 60 s). The probed
   indexes come from the catalog. Best effort: a timeout or error skips it.
   Writes of at least `VG_WRITE_PREFETCH_MIN_QUADS` (1,000) quads only;
   `VG_WRITE_PREFETCH=0` turns it off. Tests:
   `tests/unit/sparql_sql/test_write_prefetch.py` and
   `tests/integration/test_write_prefetch.py`.
3. **Maintenance waits for large writes** (`write_activity.py`). A write of at
   least `VG_MAINTENANCE_YIELD_MIN_QUADS` (1,000) quads holds a shared
   transaction-level advisory lock. Before each step, the maintenance job waits
   while any are held, for at most `VG_MAINTENANCE_YIELD_MAX_S` (120 s; 0 turns
   it off). The slow writes that remained without the rebuild had mostly
   started during a long maintenance cycle, whose full-space scans evict the
   write's index pages. A step already running is not paused. Also
   new: `VG_MAINTENANCE_MAX_PARALLEL_WORKERS`, unset by default, caps parallel
   workers for maintenance queries. Tests:
   `tests/unit/test_maintenance_yields_to_large_writes.py` and
   `tests/integration/test_maintenance_yields_to_large_writes.py`.

**Measured on the vg test stack** (a decision-shaped write of 8,165 quads,
replayed cold, 3 runs per arm; the host was swapping, so the timings are
indicative only):

| | Before | 1 | 1 + 2 |
|---|---|---|---|
| Write, wall | 3.19-3.26 s | 2.73-2.84 s | 2.20-2.38 s |
| Term and quad insert | 2.08-2.16 s | 1.94-2.10 s | 0.65-0.81 s |
| Quad-insert disk reads | ~18,800 | ~18,800 | ~1,010 |

**To confirm on a deployment:** the `BULK insert` log over at least 50 decision
writes, against the same deployment's numbers from before (`histograms=0.000s`
on these writes, and a much lower `total`), and the maintenance job's "waited N
s for K large write(s)" lines.

Candidates 2-4 above stay open.
