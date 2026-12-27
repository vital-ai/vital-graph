# 377 — A 10,000-quad write rebuilds the whole space's value histograms under its entity lock

## Status: FIXED 2026-12-23, unit- and integration-tested on the vg test stack; not yet in production. The same release makes the insert itself cheaper ("Follow-on in the same release" below)

## What

`add_rdf_quads_batch_bulk` rebuilt the value histograms (`resync_value_stats`)
for the WHOLE space whenever one batch held `REBUILD_MIN_QUADS` (10,000) quads
or more (`c08abec8`, 2026-08-15). The gate was meant to catch a bulk load, but
it looked only at the batch, never at the space it was going into.

A client's decision service writes one entity graph of 10,006–13,548 quads per
decision (after server-property stamping) into an underwriting space of about
92M quads. Every one of those writes:

- scanned the whole space to rebuild every histogram;
- did it inside the write's own transaction, while `upsert_objects_atomic`
  held the entity lock;
- held row locks on the histogram table until the write committed, so two
  concurrent decision writes blocked each other's rebuild.

The client's VitalGraph client times out at 30 s and retries. The retry, and
the client's own retries, waited on the first write's entity lock and failed
with `upsert_objects_atomic LOCK TIMEOUT after 10s`, while the first write
landed later. The client read that as "not stored" and re-ran its upstream
decision: 123 extra upstream decisions in 7 days, each leaving an orphaned
decision graph.

## Evidence (production logs, 7 days to 2026-12-24)

One write, 1,465 objects:

    BULK insert: tq_insert=21.465s [unnest] (2063 terms + 10286 quads)  edge_sync=2.129s
      fe_sync=3.276s  slot_sort_sync=2.858s  fprop_sync=0.831s  histograms=60.017s
      wal=115.1/156.1 MB  total=90.688s
    WARNING value histogram rebuild skipped for <space>:
    upsert_objects_atomic: 90.810s ... lock=0.001s ... write=90.694s commit=0.004s

The rebuild ran into the pool's 60 s `command_timeout`, was rolled back to its
savepoint, and changed nothing. The warning was empty because asyncpg's
client-side timeout is a `TimeoutError` with no message.

All 639 writes of 10,000+ quads:

| | as run | minus the histogram phase |
|---|---|---|
| median | 39.3 s | 18.8 s |
| p90 | 84.6 s | 26.3 s |
| max | 121.2 s | 47.0 s |
| over 30 s | **597** | **24** |

- **Rebuild time:** 10.0–102.7 s, in 10 s buckets: 293 / 161 / 41 / 31 / 26 /
  66 (60 s) / 21 above.
- **Rebuild outcomes:** 551 succeeded, so the space rebuilt its histograms 551
  times in a week. 36 failed on `lock_timeout` (another write's rebuild held
  the rows), 1 on `statement_timeout`, and 51 with an empty message (the
  client-side timeout).
- **Writes under 10,000 quads** (269) never rebuild; their max was 34.1 s.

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

## Not fixed here: the insert itself (~19 s per 10,000 quads)

Full investigation and options: `planning/planning_performance/uw_write_random_key_locality_plan.md`.

With the rebuild gone, a decision write is still about 12 s for the term and
quad insert plus about 6 s for the derived-table syncs, with about 115 MB of WAL.

**Measured on production** (catalog, `pg_stat_statements` for this space's
tables, logs):

- **Quad table:** `rdf_quad` holds 92M rows in a 10 GB heap, plus 6 btrees
  totalling 29 GB.
- **Term table:** `term` holds 13.9M rows in 2.7 GB, plus 4.0 GB of indexes.
- **Derived tables:** about 15 GB more, with 7–11 indexes each.
- **Instance:** 64 GB RAM, about 15.5 GB `shared_buffers`, shared with the other
  spaces.
- **Quad insert, per row:** 0.56 ms, 1.4 disk reads, 1.9 full-page images,
  7.7 KB of WAL.
- **Term insert, per row:** 0.85 ms, 2.6 disk reads, 2.5 full-page images,
  13 KB of WAL.
- **Edge-table insert, per row:** 1.8 ms and 4.1 full-page images.
- **Linear:** per-quad cost is flat across batch sizes (0.7–1.2 ms per quad), so
  nothing is superlinear.
- **WAL accounted for:** 10,286 × 7.7 KB + 2,063 × 13 KB ≈ 106 MB, against the
  115 MB logged.

**Inferred:** the keys are hash UUIDs, so each new row lands on a cold leaf
page of every index. That costs a disk read, and a full-page image on the first
touch after a checkpoint. The WAL is a symptom of that, not a separate cost.

Candidates, not done:

1. **Fewer quads per write (client side).** Cost is linear, so this is the
   biggest lever.
2. **The trigram GIN index on `term.term_text`.** It is 2.4 GB, with 49 scans
   ever on this space (the last on 2026-11-06), but it is maintained on every
   text term. Low use on one deployment doesn't make it unneeded: VitalGraph is
   general purpose. Any change has to keep every expressible text search on an
   index path, or record the slower path as a decision.
3. **`idx_quad_subj`.** It duplicates the leading column of `rdf_quad_pkey`.
   Dropping it saves about 1/7 of the quad index maintenance, but it serves
   16.1B scans as a much smaller index. A drop needs every generated query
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
   it off). On production, 22 of the 24 writes still over 30 s without the
   rebuild had started during a long maintenance cycle, whose full-space scans
   evict the write's index pages. A step already running is not paused. Also
   new: `VG_MAINTENANCE_MAX_PARALLEL_WORKERS`, unset by default, caps parallel
   workers for maintenance queries. Tests:
   `tests/unit/test_maintenance_yields_to_large_writes.py` and
   `tests/integration/test_maintenance_yields_to_large_writes.py`.

**Measured on the vg test stack** (a production-shaped decision of 8,165 quads,
replayed cold, 3 runs per arm; the host was swapping, so the timings are
indicative only):

| | Before | 1 | 1 + 2 |
|---|---|---|---|
| Write, wall | 3.19-3.26 s | 2.73-2.84 s | 2.20-2.38 s |
| Term and quad insert | 2.08-2.16 s | 1.94-2.10 s | 0.65-0.81 s |
| Quad-insert disk reads | ~18,800 | ~18,800 | ~1,010 |

**Projected for production,** not measured: the term and quad insert from
about 12 s to 3-4 s, and about 3 s off the syncs, so a decision write from
about 19 s to roughly 7-8 s. To confirm after deploy: the BULK insert log over
at least 50 decision writes against the baseline above (median 18.8 s, p90
26.3 s without the rebuild), and the maintenance job's "waited N s for K large
write(s)" lines.

Candidates 2-4 above stay open.
