# 356 — The main KG edge drift probe runs its last four statements on the user-query timeout, and has not completed once

## Status: OPEN 2026-12-02. The cause is inferred from the code and production's timings. Measured on the vg stack 2026-12-02 at 1.02 M edge rows: every statement completes in 7 s or less, so the cancel does not reproduce at that size. The likely statement is `edge_table_dangling_endpoints`: 2 index probes per edge row, 13.6 M on production.

Found while confirming `355` on production (`v0.0.108`, rev 102).

## Found

`edge_integrity` on the main KG space has ended in a statement timeout on every attempt in
the logs, back to at least 2026-11-20 (read-only, CloudWatch `/ecs/vitalgraph-prod`):

    edge_integrity: drift probe TIMED OUT for <main KG> (QueryCanceledError: canceling
    statement due to statement timeout) — skipping this space, so its derived table will
    NOT be repaired; backing off N min before trying again

| attempt (UTC) | back-off logged | time on the main KG space (cycle line) |
|---|---:|---:|
| 2026-11-30 22:16 | 1,440 min | 106.5 s |
| 2026-12-01 22:23 | 1,440 min | 121.2 s |
| 2026-12-02 03:28 (after the `v0.0.108` restart) | 60 min | 145.9 s |
| 2026-12-02 09:32 | 120 min | 164.4 s |
| 2026-12-02 15:32 | 240 min | 104.3 s |
| 2026-12-02 21:38 | 480 min | 166.7 s |

- **Nothing comes of it.** The probe is the only thing that decides whether the main KG edge
  table is backfilled, so that table has not been checked or repaired in at least 12 days.
  The orphan, dangling-endpoint and unreachable-object reports for the main KG space are
  missing for the same reason.
- **It still costs 104-167 s an attempt.** `270`'s back-off spaces the attempts out (1 h,
  doubling to 24 h), but it lives in memory, so every deploy starts again at 1 h. The four
  attempts on 2026-12-02 cost ~580 s.
- **Devin's "edge_integrity ~283 s"** (21:41 cycle) is this attempt (166.7 s) plus the UW
  space's probe (109.3 s), which completes.

## Why (from the code)

`_run_edge_integrity` (`vitalgraph/process/maintenance_job.py`) gives the maintenance budget
(`maintenance_timeouts`: `statement_timeout` 15 min) only to the drift count:

    async with self._pool.acquire() as conn:
        async with maintenance_timeouts(conn):          # 15 min
            probe_data_changed(...)
            edge_table_drift(...)                       # count over the edge quads
        edge_table_orphan_rate(...)                     # pool's own fences:
        edge_table_untyped_rate(...)                    #   statement_timeout 60 s
        edge_table_dangling_endpoints(...)              #   on production
        unreferenced_kg_objects(...)

The other four run after the `async with` has restored the pool's `statement_timeout`, which
is 60 s on production (the user-query limit). The layout dates from `164d9dee`
(2026-09-03, "every repair gets the maintenance budget, not just the probe"). The probes added
next to the drift count were placed after the block.

The timings point the same way. A cancel at the 15-minute limit would come after ~900 s. These
come after 104-167 s, which fits a drift count of ~45-105 s followed by one statement cut off
at 60 s. `270` (2026-10-16) described the same pattern, "each a ~2-minute scan that produced
nothing", and added the back-off without asking which statement was cancelled.

**Not yet known:** which of the four is cancelled. The likely candidates are
`edge_table_dangling_endpoints` and `unreferenced_kg_objects`, which are unsampled
anti-joins. Their docstrings say "seconds on 3.4 M rows", but the main KG edge table is
larger. `edge_table_orphan_rate` samples 200 rows, and `edge_table_untyped_rate` is cheap.

## Measured on the vg stack (scratch EC2, 2026-12-02): too small to reproduce

`test_scripts/debug/_issue356_edge_probe_timings.sh`, on `uw_prodshape`, the largest KG
space in `vgtest_core`: 1.02 M edge rows and 14.4 M quads. Production's main KG has 6.8 M
edge rows and ~79 M quads. Postgres was restarted and the OS page cache dropped first. Five
runs each, with `statement_timeout` at 15 min:

| statement | min | median | max (first run, cold) |
|---|---:|---:|---:|
| drift: quad `count(DISTINCT ...)` | 2.9 s | 2.9 s | 3.3 s |
| drift: edge `count(*)` | 0.0 s | 0.0 s | 0.0 s |
| `edge_table_orphan_rate` | 0.0 s | 0.0 s | 0.1 s |
| untyped: NULL count | 0.0 s | 0.0 s | 0.0 s |
| `edge_table_dangling_endpoints` | 3.0 s | 3.0 s | **6.6 s** |
| `unreferenced_kg_objects` | 0.6 s | 0.6 s | 4.0 s |

At 60 s, all six completed. **The cancel does not reproduce at this size**, so the
measurement doesn't settle which statement production loses.

Where it points:

- **`edge_table_dangling_endpoints` is the one whose cost grows with the edge table and
  with a cold cache.** Its plan is two nested-loop anti-joins, each probing
  `quad_subj` once per edge row: 2 × 1,023,119 probes and 7.2 M buffer hits, all
  in cache here. On production that is 2 × 6.8 M = 13.6 M probes into the main KG quad
  index. This is the same pattern as `355`, where 3.76 M index probes ran ~16 s warm and
  ~250 s cold on production's storage. Scaled linearly from this run, it is 20-45 s with
  the index cached, and far more without it.
- **`unreferenced_kg_objects` uses a hash anti-join and a merge anti-join**, each a
  single pass with no per-row probes. It is the cheaper of the two at any size.
- **`edge_table_untyped_rate` cannot be the cancelled statement.** It catches every
  exception and returns 0.0 (the "column not migrated" path), so a timeout there would
  not reach `log_probe_failure`. That is a smaller defect of its own: a timed-out count
  reads as "nothing untyped".

Naming the statement for certain needs one of two runs:

- a read-only timing of `edge_table_dangling_endpoints` on production (on request), or
- a vg-stack space at production's size, which `vgtest_core` does not have.

The fix in the plan doesn't depend on which statement it is: all four move under the
maintenance budget.

## Plan

1. **Measure (read-only, production, on request; or on the vg stack at production scale).**
   Time each of the five statements on the main KG space with `statement_timeout` at 15 min:
   five runs each, min/median/max. This shows which one passes 60 s and by how much. If one
   needs minutes even with the larger budget, giving it that budget is not enough on its own.
2. **Fix.** Run all five inside `maintenance_timeouts`, as `164d9dee` intended. If a
   statement measured in step 1 is too expensive to run every attempt, give it its own
   interval or gate, as `331` did for the integrity probes.
3. **Test.** A unit test in the style of `tests/unit/test_maintenance_edge_integrity_conn.py`:
   every statement the probe issues runs with the raised `statement_timeout`. It should fail
   on the current code.
4. **Verify** on the vg stack: the probe completes on the largest KG space with a 60 s pool
   `statement_timeout`, matching production's setting.
5. **After the deploy:** on production, the main KG space logs a completed probe, with a
   drift figure, instead of `TIMED OUT`. If the drift is large, the backfill that follows is
   the real cost. Read that before calling this done.
