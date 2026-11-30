# 355 — The UW edge type-agreement scan costs 98-293 s at a near-constant size, and is most of what type agreement still costs

## Status: OPEN 2026-11-30. M1 done: the scan went ~16 s → ~250 s at the `v0.0.104` rollout, which shipped `346`'s prewarm order, and the indexes it probes are no longer warmed. M2 and M3 need the VPN; M4 needs the scratch stack.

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
