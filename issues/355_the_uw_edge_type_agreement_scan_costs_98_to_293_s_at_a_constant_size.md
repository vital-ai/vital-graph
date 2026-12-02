# 355 — The UW edge type-agreement scan costs 98-293 s at a near-constant size, and is most of what type agreement still costs

## Status: FIXED 2026-12-01: the edge statement runs with the index scans off (session SETs, restored after). Unit-tested (2 of the 5 new tests fail on the unfixed code; unit suite 6,469 passed, 0 failed). VERIFIED on the vg test stack with the real refresh, cold: 5.4-6.0 s against the old plan's 86.2-86.4 s. DEPLOYED 2026-12-02 03:18 UTC in `v0.0.108-prod` (task definition rev 102, 2/2 tasks, built from `53cece8d`; test service `vitalgraph-test:70` first). CONFIRMED on production over 19 h: UW edge 10.6-11.4 s a run (7 runs), down from ~265 s; type agreement in total ~26 s/h, down from ~125. Expected on production: UW edge ~265 s → ~20 s or less a run.

Follow-up to `354` (deployed `v0.0.107`) and to `344`'s "Not done" line about the
write-time flag.

## Found

From production's `type agreement:` lines over 66.9 h after `354` (2026-11-28 03:20 →
2026-11-30 22:15 UTC, read-only; table in `issues/354`):

| space (role) | kind | runs | per hour | total | per run min / med / max |
|---|---|---:|---:|---:|---|
| UW | edge | 27 | 0.40 | 7,055 s | **98 / 268 / 293 s** |
| UW | frame | 28 | 0.42 | 775 s | 15 / 25 / 58 s |
| business KG | edge + frame | 52 | 0.78 | 505 s | 5 / 6-14 / 15 s |
| main KG | | 0 | | | (never quiet for 30 min) |

- **UW edge is 85 % of what is left:** ~105 s/h of a ~125 s/h total.
- **Its cost per run does not track its size.** It scanned 3.46 M → 3.54 M edge rows (+2 %)
  in 98-293 s. Earlier windows also differ: a 216 s mean before `349`, a 121 s mean after it.
- **Two of the 27 were born stale.** A write landed during a ~265 s scan. A shorter scan
  would be born stale less often.
- `ms` in the log line times the agreement statement alone. The `count(*)` before it
  (`refresh_type_agreement`) is not included, so the real cost of a run is higher.

## The statement (`edge_type_agreement.py`, `refresh_type_agreement`)

    SELECT 1 FROM <sp>_edge e
    LEFT JOIN <sp>_rdf_quad rt
           ON rt.subject_uuid = e.edge_uuid
          AND rt.predicate_uuid = $1            -- rdf:type
    WHERE rt.object_uuid IS DISTINCT FROM e.edge_type_uuid
    LIMIT 1

On a space where everything agrees, the `LIMIT 1` never stops it early. It has to visit
every edge row, plus its `rdf:type` quad(s), to prove that none differ.

## Two questions, in order

### Q1. What makes one run take 98 s and another 293 s? (measure first)

Hypotheses:
1. **Cache state.** The plan reads the same pages each time, and the run time follows how
   many are already in shared buffers or the OS cache. UW is the prewarmed space on
   production (`VG_PREWARM_SPACES`), but the quad table is larger than the 12 GB prewarm
   budget.
2. **Plan choice.** The planner switches between a hash join over all `rdf:type` quads and a
   nested loop of index probes, depending on stats or ANALYZE timing.
3. **Contention.** Runs overlap other heavy work: the same cycle's `stats_recompute`, or an
   ANALYZE, or user load at that hour.
4. **Heap fetches.** An index-only scan has to visit the heap because the visibility map
   is not all-visible on a continuously written table.

Measurements, all read-only on production:
- **M1, CloudWatch.**
  - Each UW edge run's `ms`, against the hour of day.
  - Against what else the same cycle ran: the cycle line's `steps=` / `spaces=`, e.g.
    `stats_recompute[<UW>]` or `analyze(<UW>)`.
  - This tests hypothesis 3, and partly 1.
- **M2, `pg_stat_statements`.**
  - The agreement statement's bucket: calls, mean time, and `shared_blks_read` vs
    `shared_blks_hit`.
  - The bucket mixes UW and business KG, but UW dominates its time.
  - A high read share supports 1.
- **M3, plan without running it.**
  - `EXPLAIN` (no `ANALYZE`) on UW.
  - The sizes of the edge and quad tables and their indexes, and `relallvisible / relpages`.
  - This tests 2 and 4.
- **M4, vg test stack, `EXPLAIN (ANALYZE, BUFFERS)`.**
  - The same statement on the largest edge table, 5 runs cold and 5 warm (min / med / max).
  - Cold means a restart with a dropped OS cache.
  - This separates hypothesis 1 from the rest. The local plan only counts if it matches
    production's M3 plan (see `330`).

### Q2. Should the maintenance job scan at all?

Decide after Q1. Options:

| option | what it does | cost |
|---|---|---|
| A. leave as is | ~105 s/h on UW edge, about 3 % of one core; main KG never gets a verdict | nothing |
| B. make the scan cheaper | whatever Q1 finds: a better plan, index-only access, or scanning only the rows written since the last verdict | small to medium, and depends on Q1 |
| C. scan less often on UW | a longer `VG_TYPE_AGREEMENT_QUIET_S` per space | a verdict returns later; does nothing for the main KG |
| D. write-time flag | keep agreement as an invariant where `edge_type_uuid` / `frame_type_uuid` are written (`344`'s durable fix); no scan for a written space | larger: every write path that sets the column, plus a one-time scan per space |

What to decide with:
- **What a verdict is worth.** How many production queries read a TRUE verdict and absorb
  the type join (`182`: up to 6.8x fewer buffers on the edge constraint), against how
  many find none. Measure it from `plan_decisions` / the query log on the UW and main KG
  spaces.
- **Only D gives the main KG space a verdict.** It is never quiet for 30 min, so B and C
  do nothing for it. If its queries would gain from absorption, that, not UW's 105 s/h,
  is the argument for D.
- **What B leaves.** If B brings UW edge under ~30 s and the main KG would gain little, D
  is not worth it.

## Measurements

### M1 (2026-11-30, read-only CloudWatch, production streams only): the scan went from ~16 s to ~250 s at the `v0.0.104` rollout

The "98-293 s" range above is mostly one number. Since `354`, 25 of the 27 UW edge runs
took **243-293 s**. 98 s was a single outlier (2026-11-29 14:20 UTC).

The full history of the UW edge line from 2026-11-20:

| period | edge rows | per run |
|---|---:|---|
| 2026-11-20 → 2026-11-23 22:26 UTC | 2.86 M → 3.12 M | **13-20 s**, a few at 25-58 s |
| 2026-11-24 00:48 → 2026-11-25 | 3.13 M → 3.36 M | **218-255 s**, one 20 s |
| 2026-11-26 → 2026-11-28 02:17 | 3.36 M → 3.46 M | **bimodal**: 14-24 s or 239-258 s, some 56-166 s |
| after `354` (2026-11-28 03:20 →) | 3.46 M → 3.54 M | 243-293 s, one 98 s |

- **The step is at the `v0.0.104` rollout** (2026-11-23 22:18-22:23 UTC). The rows grew
  0.3 % across it, and the statement did not change: `344` (`ef379d91`, in that release)
  changed when it runs, not what it runs.
- **`v0.0.104` also shipped `346`, prewarm by measured access, and UW is the prewarmed
  space.**
  - Before 346 the 12 GiB cap was filled "core indexes first, largest first", so
    `rdf_quad_pkey` (3.7 GiB) and `quad_ps` (2.1 GiB) were always warm (346's "Found").
  - The prewarm job's own log lines (2026-11-30 22:19-22:22 UTC) list, among the 32
    relations NOT warmed on UW: `rdf_quad_pkey`, `quad_ps`, `quad_ctx_pred`, `edge_pkey`,
    `edge_ctx`, `edge_src_dst`.
  - The statement probes the quad table by `(subject_uuid, predicate_uuid)`. The indexes
    that serve that are `rdf_quad_pkey` `(s, p, o, c)` and `quad_ps` `(p, s)`, and neither
    is warmed now.
- **Hypothesis 1, cache, is now the leading one, in a specific form.** 346 ranked by access
  per MiB, the scan's index fell out of the warm set, and a once-an-hour 3.5 M-probe scan
  is too rare to earn its way back in. The bimodal period fits pages sometimes left
  resident by other reads.
- **Hypothesis 3, contention within the job, is ruled out.** The steps of a cycle run one
  after another, so this scan does not overlap the same cycle's `stats_recompute`.
  Comparing it with what else the cycle ran shows no pattern: 277-339 s with or without a
  stats recompute in the cycle.
- **An aside, not this issue.** In the same 4 minutes the prewarm passes, about one a
  minute, re-read 6.9-83.5 % of the 1.57 M-block cap (up to 10 GiB in one pass). That is
  `346`'s re-read metric, and it looks worse than the 59/343 measured on 2026-11-25.
  Worth a separate look.

Not yet known, and needed before choosing a fix:
- **M3:** which plan production runs (nested loop over `rdf_quad_pkey`, or a merge over
  `quad_ps`, or a hash).
- **M2:** the share of the statement's blocks that are read rather than hit.
- **M4:** cold against warm on the same plan.

Production's database is reachable only through the VPN (security group: the app's tasks,
the VPN, the DMS lambda). The read-only script is
`test_scripts/debug/_issue355_prod_readonly.py`.

M4 cannot run on the development Mac. It had 38.8 GB of swap in use on 2026-11-30, so its
timings would be meaningless. It needs the scratch EC2 stack.

### M4 (2026-12-01, vg test stack on the scratch EC2 instance): cold random heap reads, and a sequential plan avoids them

`test_scripts/debug/_issue355_cold_warm.sh` ran on `vgtest_core`'s `uw_prodshape` (a copy
of the UW space's shape):
- 1.02 M edges, 14.4 M quads, 2.05 M of them `rdf:type`;
- quad heap 1.6 GB, `rdf_quad_pkey` 1.5 GB, `quad_ps` 680 MB;
- `shared_buffers` 8 GB.

Method:
- each figure is `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)` of the statement exactly as
  `refresh_type_agreement` issues it;
- the app container was stopped, so nothing else ran;
- 5 runs per condition (3 for the sequential plan); every condition was within 1-3 % across
  its runs, so the table gives the median.

| plan | cold | OS cache warm | warm | heaps warm, indexes cold |
|---|---:|---:|---:|---:|
| **default:** Merge Left Join, `idx_edge_edge` x `quad_ps` (plain index scan) | **86.3 s** | 3.3 s | 2.3 s | 2.5 s |
| `enable_nestloop = off` | 86.3 s (same plan) | 3.6 s | 2.4 s | 2.6 s |
| **sequential:** index and bitmap scans off; Parallel Hash Right Join of two parallel seq scans, 2 workers | **4.9 s** | 0.75 s | 0.71 s | 0.67 s |

The conditions:
- **cold:** Postgres restarted and the OS page cache dropped before each run;
- **OS cache warm:** Postgres restarted only;
- **warm:** back-to-back runs;
- **heaps warm, indexes cold:** both heaps `pg_prewarm`ed after a cold restart.

What it shows:
- **The cost is the quad heap, not the indexes.**
  - The default plan walks `quad_ps` for the `rdf:type` range in subject order, and
    fetches one heap row per type quad for `object_uuid`. Those fetches land in random
    heap order: 2.08 M buffer accesses, 235 k distinct pages read cold.
  - The cold run is bounded by IO: ~2,700 reads/s, one at a time.
  - With the indexes cold and the heaps warm it costs 2.5 s, with only 16 k pages read.
- **(Corrected by M3 below: the vg stack chose a different plan from production's.)**
  This bullet read: "This corrects M1's reading. 346 leaving `rdf_quad_pkey` / `quad_ps`
  out of the warm set is not what costs 250 s." That holds only for the merge plan.
  Production probes `rdf_quad_pkey` once per edge, so for production M1's reading stands. Production behaves like the *cold* column: neither the quad
  heap pages nor the edge heap pages are resident in shared_buffers or the OS cache.
  Scaled by edges (3.5 M / 1.02 M = 3.4x), cold ≈ 290 s and warm ≈ 8-11 s, against
  production's ~265 s now and ~16 s before `v0.0.104`.
  - Why the pages stopped being resident at `v0.0.104` is not measured.
  - The candidate: prewarm passes about a minute apart re-read up to 10 GiB each (M1's
    aside). That would churn both caches.
  - That belongs to `346`, and is worth its own look whatever is done here.
- **The sequential plan reads the same ~219 k pages in order**, in parallel, with no
  per-row heap fetch.
  - **17x faster cold, 3x faster warm.**
  - The hash of 1.02 M edges took one batch, 72 MB per worker.
  - Its seq scans use PostgreSQL's bulk-read ring buffer, so unlike the index plan they
    do not evict other relations from shared_buffers.
  - Scaled to production, cold ≈ 17 s.
- **The two plans are close in the planner's view.** The default merge plan costs 327 k
  and the sequential one 401 k, so production may well pick the same plan. M3 must show it.

### M2 + M3 (2026-12-01, read-only on production, over the VPN): production probes `rdf_quad_pkey` once per edge

`test_scripts/debug/_issue355_prod_readonly.py` ran in one read-only transaction:
`EXPLAIN` only, catalog reads, `pg_stat_statements`.

**Production's plan (UW space) is not the vg stack's:**

    Limit  (cost=0.56..1.05 rows=1)
      ->  Nested Loop Left Join  (cost=0.56..3332385.94 rows=6826470)
            Filter: (rt.object_uuid IS DISTINCT FROM e.edge_type_uuid)
            ->  Seq Scan on <uw>_edge e  (rows=3756066)
            ->  Index Only Scan using <uw>_rdf_quad_pkey on <uw>_rdf_quad rt  (cost=0.56..0.84 rows=2)
                  Index Cond: ((subject_uuid = e.edge_uuid) AND (predicate_uuid = '<rdf:type>'))

- **It is 3.76 M index-only probes into `rdf_quad_pkey` (5.53 GiB), in edge-heap order,
  which is random in the index.** Both heaps are 90 % all-visible, so heap fetches are
  minor.
- **The planner picks it because of `LIMIT 1`.**
  - It estimates that 6.8 M rows pass the "differs" filter, so it costs the plan at its
    first row: 1.05.
  - On a space that agrees, no row passes, so it runs to the end.
  - Without the limit, the nested loop costs 3.33 M against the hash join's 1.83 M.
  - The vg stack's copy got a merge join (M4), because its sizes and stats differ. This
    is the case the note on accepting plan fixes against the production plan warns about.
- **So M1's reading stands for production.** Before `346` the prewarm kept
  `rdf_quad_pkey` resident, and 3.5 M probes into a warm index took ~16 s. Since `346`
  it is in the "NOT warmed" list, and each probe risks a read: ~250 s.
- **The same transaction with `enable_indexscan / enable_bitmapscan / enable_indexonlyscan
  = off`** plans the parallel hash join M4 timed:

      Limit  (cost=86359.12..86359.38 rows=1)
        ->  Gather  (Workers Planned: 2)
              ->  Parallel Hash Right Join  (cost=85359.12..1147799.15)
                    Hash Cond: (rt.subject_uuid = e.edge_uuid)
                    ->  Parallel Seq Scan on <uw>_rdf_quad rt   Filter: (predicate_uuid = '<rdf:type>')
                    ->  Parallel Hash  ->  Parallel Seq Scan on <uw>_edge e

  So the candidate fix does change production's plan: it is the production A/B.
- **Sizes:**
  - quad heap 5.76 GiB, `rdf_quad_pkey` 5.53 GiB, `quad_ctx_pred` 5.02 GiB, `quad_ps`
    3.18 GiB, edge heap 0.38 GiB;
  - settings: `shared_buffers` 15.5 GiB, `work_mem` 32 MB, `hash_mem_multiplier` 4,
    `max_parallel_workers_per_gather` 2, `random_page_cost` 1.1.
  - The hash of 3.76 M edges is ~250 MB, so it may take a few batches at 128 MB of hash
    memory per process. Cheap next to the reads.
  - Production has no `pg_buffercache`, so residency was not read.
- **M2, `pg_stat_statements` (cumulative since 2026-07-30; one bucket for every space's
  copy of the statement, as the pgss note warns):** 5,925 calls, 160.0 k s in total, of
  which **109.9 k s (69 %) is block read time**. Only 5.3 % of blocks are reads, but they
  are most of the time. The statement is IO-bound, as M4 found cold.

**Expected effect on production.** The hash plan reads the edge heap and the quad heap
once, in order: ~6.1 GiB. On the vg stack it read 1.7 GiB in 4.9 s cold (~350 MB/s), so
on production expect ~18 s cold, a few seconds warm. That is against ~265 s now and ~16 s
before `v0.0.104`, so UW edge would cost ~7 s/h instead of ~105 s/h. It also stops this
statement depending on what prewarm keeps.

## Candidate fix (B), not made yet

`refresh_type_agreement` runs the edge statement with
`SET LOCAL enable_indexscan / enable_bitmapscan / enable_indexonlyscan = off`, in its own
transaction. It is a maintenance statement that always visits every row, so a full
sequential plan is the right shape whatever the cache holds. The frame statement (UW frame
25 s) is worth the same test.

1. ~~M3, production's plan~~ and ~~the production A/B~~: done above. Production runs the
   nested loop, and the settings turn it into the hash join.
2. **Still to do: the frame statement.** Production's plan, the same A/B, and timing on the
   vg stack. UW frame costs 25 s a run, so it is a smaller prize.
3. **The fix itself.**
   - `SET LOCAL` inside a transaction around the edge statement in
     `refresh_type_agreement`, or the frame statement too if step 2 shows the same.
   - A unit test that the settings are issued and restored.
   - A vg-stack run of the real refresh, cold.
4. **On production after deploy:** the UW edge `ms` in the `type agreement:` line should
   fall from ~265 s to ~20 s or less.

With B, Q2 comes down to whether the main KG space needs a verdict at all. At ~17 s a
run, UW's rescans cost ~7 s/h, and only the write-time flag (D) gives the main KG one.

## Fix (2026-12-01)

`refresh_type_agreement` (`edge_type_agreement.py`) runs the EDGE statement with
`enable_indexscan`, `enable_bitmapscan` and `enable_indexonlyscan` off
(`_SEQUENTIAL_SETTINGS`).
- **How:** session `SET`s, each restored in `finally` to the value read with `SHOW`
  beforehand, as `statement_timeout` already was. A `SET LOCAL` would outlive a savepoint
  and leak into the caller's transaction.
- **The frame statement is left to the planner.** Production's plan for it (read-only,
  2026-12-01):
  - UW already runs a merge join over `quad_ps`.
  - With the settings off, UW gets a single-process hash join the planner costs at
    855 M, against 1.3 M for the current plan. That is unmeasured, and frame costs 25 s a
    run.
  - Business KG runs a nested loop, ~14 s a run; nothing points to a problem there.

**Unit tests**, `tests/unit/sparql_sql/test_type_agreement_edge_scan_runs_sequentially.py`:
- the edge scan runs with the three settings off;
- the frame scan does not;
- every setting is restored afterwards, including an operator's own non-default value;
- they are restored when the scan times out.

The first and the last fail on the unfixed module. `test_unprovable_agreement_is_not_rebought`'s
fake connection now answers any `SHOW`, so the new reads are not counted as scans.

**Verified on the vg test stack** (scratch EC2, `vgtest_core`, 2026-12-01).
`test_scripts/debug/_issue355_refresh_cold.sh` drives the REAL `refresh_type_agreement`
on `uw_prodshape`:
- the app's maintenance job excludes the space;
- every run starts cold: Postgres restarted and the OS page cache dropped;
- the control is the same code with `_SEQUENTIAL_SETTINGS = ()`.

| run (3 each) | fixed | control |
|---|---:|---:|
| edge alone | **5.4 / 6.0 / 5.5 s** | 86.2 / 86.4 / 86.4 s |
| full refresh (frame, then edge) | frame 69.3-69.6 s, edge **5.0-6.8 s** | frame 69.2-69.4 s, edge 18.9-19.2 s |

- **Every verdict is `agrees=True`, as with the old plan,** and after every run the session
  shows the three settings `on` and `statement_timeout` back to what it was.
- **The full refresh's edge control is faster than edge alone (19 s, not 86 s)** because
  the frame scan runs first and warms part of the quad table. The fix does not depend on
  that.
- **This copy's frame scan is 69 s cold.** On production UW it is ~25 s. It is not changed
  here: its production plan is already a merge join.

**On production after deploy, check:**
- the UW edge `ms` in `type agreement:` lines: ~265 s now, expected ~20 s or less;
- `type_agreement[<UW>]` in the cycle line's `spaces=`: ~280-340 s now, expected about
  the frame time plus ~20 s.

## On production after the deploy (2026-12-02, read-only CloudWatch, production streams only)

`v0.0.108-prod`, task definition rev 102, rolled out 03:18 UTC. Every `type agreement:`
line from then to 22:20 UTC (19.0 h):

| space (role) | kind | runs | per run min / avg / max | total | before (`v0.0.107`, 66.9 h) |
|---|---|---:|---|---:|---|
| UW | edge | 7 | **10.6 / 10.9 / 11.4 s** | 76 s | 98 / 268 (median) / 293 s |
| UW | frame | 7 | 16.8 / 44.3 / 65.8 s | 310 s | 15 / 25 (median) / 58 s |
| business KG | frame | 7 | 13.2 / 14.7 / 16.0 s | 103 s | 12-15 s |
| business KG | edge | 7 | **0.7 / 0.7 / 0.8 s** | 5 s | 5-7 s |
| main KG | | 0 | | | 0 |
| **total** | | **28** | | **495 s = ~26 s/h** | ~125 s/h |

- **The fix holds on production:** UW edge took 10.9 s on average over 3.86 M edges, with
  a 0.8 s spread across 7 runs. That is below the ~18 s cold estimate, so production reads
  the heaps at least partly warm. The run time no longer depends on what prewarm keeps.
- **The business KG edge scan also fell, 5-7 s → 0.7 s,** with the same plan change.
- **Every run is ABSORBABLE.** No scan was born stale, none timed out, and no refresh
  failed.
- **Type agreement in total: ~26 s/h,** against ~125 s/h after `354` and ~216 s/h after
  `349`. The largest remaining line is UW frame (~16 s/h). Its plan is unchanged, and it
  varies 17-66 s with cache state. Not worth acting on at this size.
- **The scans stop after 13:04 UTC.** That is consistent with `354`'s quiet gate staying
  closed while UW is written through the US day: there are no failures or timeouts, and
  the maintenance job ran 134 cycles since the rollout, none aborted, the last at
  22:20 UTC. The job does not log why a space was skipped, so the gate cannot be
  confirmed as the cause from the logs alone.
