# 351 — The stats recompute is a full scan that outgrew its time budget

## Status: FIXED 2026-12-28 in the plan (confirmed against a deployment's own plan with `EXPLAIN`), unit- and integration-tested on the vg test stack; timed on a 14.4M-quad space (no slower; that space's sort never spilled, so the gain is not shown there); a timing on a space large enough to spill is NOT yet done. Also fixed: the cancelled run's hidden error, and a timed-out run is backed off.

## What

`recompute_stats_tables` (`sync_stats_tables.py`) rebuilds a space's `rdf_stats`
from scratch: one `GROUP BY (predicate, object, context)` over the whole quad
table, ranked per (predicate, context) and cut to the top `STATS_KEEP_DEFAULT`.
The maintenance job runs it for each written space once per
`STATS_RECOMPUTE_INTERVAL_S` (3600 s).

Its docstrings say it takes 13-20 s, flat in quad count. That was measured on
spaces of 12-46M quads. On a deployment's largest space it has since grown well
past the cycle budget (`STATS_RECOMPUTE_CYCLE_BUDGET_S`, 120 s, checked only
*between* spaces, so one space overruns it), then to most of an hour's
maintenance, and now to the 15-minute maintenance statement limit.

## Why it matters

- **Cost:** a full-table aggregate every hour on the shared instance. It is the
  most expensive maintenance step, and it evicts the pages that concurrent
  writes need. The large-write yield (`377`'s follow-on) only helps before a
  step starts; it cannot shorten one that is running.
- **A cancelled run repeats.** A failed recompute is not marked done, so it is
  due again next cycle and repeats the whole scan.
- **A cancelled run writes nothing.** That space plans on its previous
  `rdf_stats`. As the space grows, every run will be cancelled and the table will
  stop refreshing: the stale-statistics condition behind `139`.

## The masked error (fixed 2026-12-28)

The restore of `enable_hashagg` ran in a `finally`. After a cancel, the
transaction was aborted, the restore failed with `InFailedSQLTransactionError`,
and that replaced the real error. The warning read "Stats recompute FAILED …
current transaction is aborted, commands ignored until end of transaction
block", which says nothing about a timeout; only the cycle line's
`stats_recompute[<space>]` time, at the limit, showed it.

`recompute_stats_tables` now restores the setting on success only. The `SET`
ran inside the recompute's own transaction (or savepoint), and the rollback
reverts it, so nothing leaks, and the warning carries the timeout itself.
Test: `tests/integration/test_stats_recompute.py::test_a_failed_aggregate_raises_its_own_error_and_leaks_nothing`
(fails without the fix with `InFailedSQLTransactionError`).

## Where the time went (2026-12-28)

`EXPLAIN` (not `ANALYZE`) of the recompute's pair aggregate on a deployment's
largest space, with `enable_hashagg = off` as the recompute sets it:

    Limit
      Sort (rn, rc DESC)
        WindowAgg (PARTITION BY predicate, context ...)
          Incremental Sort (predicate, context, count DESC, object), presorted on predicate
            Finalize GroupAggregate (predicate, object, context)
              Gather Merge, 2 workers
                Sort (predicate, object, context)            <-- every partial group
                  Partial GroupAggregate (context, predicate, object)
                    Parallel Index Only Scan on idx_quad_ctx_pred

- The query grouped by `1, 2, 3` = (predicate, object, context). The planner
  reordered the key to match `idx_quad_ctx_pred` for the partial aggregate,
  but not for the merge, so a Sort put every partial group back in
  (predicate, object, context) order. The window then needed (predicate,
  context, ...) order: a second sort of every group.
- The planner estimated a small fraction of the real number of distinct
  (predicate, object, context) groups, so both sorts were costed as cheap. With
  the real group count they spill, and they were the bulk of the run.
- The visibility map was not the cause (hypothesis 2): the large quad tables
  are nearly all-visible.
- The local test database picks a serial-style merge without the first sort
  for the same SQL, which is why the docstring's "no sort" held locally.

## Fix (2026-12-28)

1. **The pair aggregate writes its keys in index order**
   (`sync_stats_tables.pair_stats_select_sql`): `GROUP BY context_uuid,
   predicate_uuid, object_uuid` and `PARTITION BY context_uuid,
   predicate_uuid`. The same deployment's `EXPLAIN` for the new SQL: the
   partials merge with no Sort, and the window's sort becomes an Incremental
   Sort presorted on (context, predicate). Parallelism is kept. The result is
   unchanged: a partition is the same rows in either key order, ranked by the
   same `ORDER BY`; the existing fairness and largest-pair tests pass.
2. **A timed-out recompute is backed off** (`_run_stats_recompute`), using the
   probes' back-off (`issues/270`): 1 h, doubling, capped at 24 h, cleared by a
   success. Any other failure still retries next cycle. An operator-forced run
   ignores it.
3. **The hidden error** (above).

Tests:
- `tests/integration/test_stats_recompute.py::test_the_parallel_pair_aggregate_sorts_no_group_set`:
  forces a parallel plan and requires no full Sort under the window. Fails on
  the old SQL with that Sort.
- `tests/unit/test_stats_recompute_backs_off_after_a_timeout.py`.
- `tests/integration/test_stats_recompute.py`: all 13 pass.

**Measured 2026-12-28** on the scratch EC2 stack (`scripts/scratch_stack.sh`,
r8g.2xlarge, `vgtest_core`, `shared_buffers` 8GB, 2 workers per gather), the
pair aggregate on `uw_prodshape2` (14.4M quads) with `EXPLAIN (ANALYZE,
BUFFERS)`, one warm-up then old and new alternating, 5 runs each:

| SQL | min / med / max | temp written | window sort |
|---|---|---|---|
| old (predicate, object, context) | 2.3 / 2.3 / 2.3 s | 0 | Sort, quicksort in memory (~31 MB) |
| new (index order) | 2.2 / 2.2 / 2.2 s | 0 | Incremental Sort |

The new SQL is no slower, and its plan has no full sort. At this size, though,
the old plan's sort fits in `work_mem`. So this space cannot show the gain on
a space whose group count makes that sort spill. **Still to do:** a timing on
a space large enough that the old plan spills. No such dataset is in the
scratch snapshots yet: `push-snapshot` one, e.g. the 74M-quad lead space. If
the scan itself is then too slow, the next lever is not rescanning the whole
table every hour (Options below).

## What is already known (from the code)

- **The pair aggregate is fenced to stream**, with `enable_hashagg = off` over
  `idx_{space}_quad_po`. As shipped it was a hash that spilled 3.5 GB on
  `sp_lead_synth_100k`; streaming took 48.2 s → 13.7 s.
- **`work_mem` is not the fix:** `work_mem = 1GB` gave 48.2 s, no change.
- **The index is the precondition.** Without `idx_…_quad_po` the fence forces a
  sort of the whole quad table.

## Hypotheses, in the order to check

1. **It is simply the full ordered pass over `quad_po`,** and IO-bound. Then the
   cost is linear in the space and only not rescanning it changes that.
2. **The streamed plan is not the one that runs.** For example, the index-only
   scan needs heap fetches because the visibility map is not all-visible on a
   continuously written table, or the sort comes back.
3. **The `row_number() OVER (PARTITION BY predicate, context ORDER BY count
   DESC)` window sorts all the groups,** and spills whatever the aggregate does.

## Options

- **Fix the plan,** if it is (2).
- **Stop rescanning the whole table every hour,** if it is (1) or (3): recompute
  incrementally, or less often for the largest spaces.
- Either way, correct both docstrings' timings.
