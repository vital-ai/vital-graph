# 356 — The main KG edge drift probe runs its last four statements on the user-query timeout, and has not completed once

## Status: OPEN 2026-12-02. Cause CONFIRMED on production 2026-12-03 (read-only): `unreferenced_kg_objects` takes 65.4 s on the main KG space, and production's `statement_timeout` is 60 s. `edge_table_dangling_endpoints` takes 47.4 s, 13 s under it. The vg stack (1.02 M edge rows) did not reproduce it. On this read, the main KG edge table needs no repair: no drift, orphans, dangling endpoints or unreachable objects.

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

## Measured on production (2026-12-03 14:05 UTC, read-only): `unreferenced_kg_objects` passes 60 s

`test_scripts/debug/_issue356_prod_probe_timing.py`: one read-only transaction with
`statement_timeout` 15 min. Each statement ran once, in the probe's order, on the main KG
space. The two anti-joins ran as `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)`. Only one run
was made because production is IOPS-bound and this is the probe's own work; that breaks
the 5-run rule, so treat the figures as one sample.

| statement | time | result |
|---|---:|---|
| drift: quad `count(DISTINCT ...)` | 45.9 s | 7,985,977 |
| drift: edge `count(*)` | 1.0 s | 7,985,977 |
| `edge_table_orphan_rate` (200 sampled) | 0.2 s | 0 |
| untyped: NULL count | 0.0 s | 0 |
| `edge_table_dangling_endpoints` | 47.4 s | 0 / 0 |
| `unreferenced_kg_objects` | **65.4 s** | 0 frames / 0 slots |

- **Production's limit is 60 s.** `statement_timeout` is 60,000 ms from the parameter group
  (`pg_settings.reset_val`). The only per-database override is `lock_timeout=10s`.
- **`unreferenced_kg_objects` passes 60 s,** so it is the statement cancelled.
  `edge_table_dangling_endpoints` finishes 13 s under the limit, which leaves no headroom:
  most of its time is the source half's cold reads (235 k reads, 77 s of I/O across three
  processes).
- **The arithmetic matches the logs.** 45.9 + 1.0 + 0.2 + 47.4 + 60 (cancel) ≈ 155 s. The
  logged attempts took 104-167 s, and the spread follows how much of the drift count and
  the dangling probe was already cached.
- **Where `unreferenced_kg_objects` spends its time:** the slot half merges 5.48 M slot
  subjects against 7.99 M edge rows, both read in index order. That is 204 k reads and
  48 s of I/O. The frame half (2.13 M frames, hash anti-join) takes ~4 s.
- **The scratch prediction was wrong about which statement.** On scratch,
  `edge_table_dangling_endpoints` was the slowest, so I expected it to be the one
  cancelled. At production's size and on production's storage, the slot merge costs more.
- **The data is clean.** The edge table matches the quads exactly (7,985,977 both
  ways), with 0 orphans in the sample, 0 dangling sources or destinations, and 0
  unreachable frames or slots. So 12+ days without the probe cost no repairs. The cost is
  ~155 s an attempt and a probe that can't report anything.

### What this changes in the fix

Moving all four statements under the maintenance budget (plan step 2) is enough to make
the probe complete. A full run then costs ~160 s on the main KG space: drift 46 s,
dangling 47 s, unreferenced 65 s. **It is held to once per 6 h on the main KG space, which is written
continuously.** The write gate alone would let it run every cycle, but `edge_table_drift`
is in `349`'s `INTERVAL_GATED_PROBES` (`PROBE_MIN_INTERVAL_S` 6 h). The `continue` on that
gate skips all five statements, not only the drift count. That interval is why
production's attempts ran ~6 h apart after the restart, while the back-off was still
1-4 h. So the fixed probe costs ~160 s per 6 h, ~27 s/h.

**The exception is a probe that does not converge.** If drift passes `EDGE_DRIFT_MIN_ABS`,
`_probe_unconverged` overrides the interval, and the whole probe, anti-joins included,
runs every cycle until the backfill catches up. On a continuously written space that is
~160 s a cycle for as long as the repair takes. Whether the two anti-joins, which only
report and never trigger a repair, should keep their own interval instead of following
the drift count's convergence is a separate decision. On this read both found nothing.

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
