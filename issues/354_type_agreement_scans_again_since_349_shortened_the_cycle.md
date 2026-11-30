# 354 — Type agreement scans again on production, likely because `349` shortened the cycle that `344`'s quiet test counts in

## Status: OPEN 2026-11-26. Cause CONFIRMED for the main KG space from production's own log lines (read-only CloudWatch, before vs after `349`). FIXED 2026-11-26: quiet is measured in time. Unit-tested (3 of the new tests fail on the unfixed code; unit suite 6,477, 0 failed). VERIFIED on the vg test stack (`vgtest_core`, scratch EC2, with a control against the old gate). DEPLOYED 2026-11-28 03:20 UTC (22:20 EST on the 27th) in `v0.0.107-prod` (task definition rev 101). On production over 66.9 h: the main KG space was never scanned, 2 of 107 scans were born stale, and the scan rate is ~125 s/h, down from ~216.

## Found

From the `353` fields on production, over 13.3 h (2026-11-26 03:46 → 17:00 UTC, after the
`v0.0.106` restart), read from CloudWatch by the deploy session:

| step | runs | per run | total | share of maintenance busy time |
|---|---:|---:|---:|---:|
| `type_agreement_refresh` | ~10 | 60-320 s | ~2,000 s | ~10 % |

`344` (deployed 2026-11-23) was meant to stop exactly this on the main KG space. On
2026-11-25 the edge-agreement scan had left the top 30 statements of an hour (it had been
13.6 %).

## Hypothesis: "quiet for a cycle" now means "quiet for ~5 minutes"

`344`'s gate is `_not_quiet_yet` (`edge_type_agreement.py:618`): a space that already
has a stored row is rescanned only when its change token equals the one seen **at the
previous cycle**. A space qualifies when nothing was written for a whole cycle.

That unit changed under it:
- **Before `349`:** a cycle was a median 433 s of work, plus the scheduler's 300 s sleep.
  "Quiet for a cycle" meant quiet for ~12 min or more.
- **After `349`:** the median cycle is 0.6 s, so cycles start ~5 min apart. A space that
  pauses its writes for 5 minutes now passes the quiet test, and gets a scan of up to
  320 s that the next write makes stale again (born stale, then a 1 h backoff, then the
  quiet test again).

So the gate holds as coded, but its threshold shrank by about 2.5x without anyone changing
it. This would also explain why it fires ~10 times in 13 h rather than every hour.

Other explanations, not yet ruled out:
- a space that really did go quiet and scanned usefully (`ABSORBABLE`);
- a space with no row yet, which scans at once by design;
- the 6 h timeout backoff expiring.

## First step (read-only, CloudWatch)

The refresh already logs every outcome per space and kind:
- `type agreement: <space> <kind> BORN STALE -- … <ms> ms scan …`;
- `type agreement: <space> <kind> rdf:type vs <col> -> ABSORBABLE | differs… (<rows> rows, <ms> ms)`;
- `type agreement: <space> <kind> refresh failed` / the timeout warning.

Query on the production streams only (`ecs/vitalgraph/*`; the group also carries
`ecs-test/*`), from 03:46 UTC:

    fields @timestamp, @message
    | filter @logStream like /^ecs\/vitalgraph\// and @message like /type agreement: /
    | sort @timestamp asc

- **Mostly `BORN STALE` on the busy spaces, minutes after a short write pause:** the
  hypothesis holds.
- **Mostly `ABSORBABLE`:** the scans are buying usable verdicts, and the cost may be
  acceptable.

The step's loop is not wrapped in `timed_spaces` yet, so `spaces=` cannot attribute it.
Wrapping it is a one-line change, worth making with any fix.

## Options, if the hypothesis holds

1. **Quiet by time, not by cycle.** Require the token to be unchanged for at least
   `VG_TYPE_AGREEMENT_QUIET_S` (say 30 min), or for longer than the space's own last
   `compute_ms` times a factor, so that a scan can finish before the next write. That
   restores and states the threshold `344` assumed, so it no longer follows the
   scheduler's cadence. Small.
2. **Lengthen the born-stale backoff** from 1 h to 6 h (`VG_TYPE_AGREEMENT_BORN_STALE_BACKOFF_S`,
   a setting, no code). It cuts the rate but does not fix the threshold.
3. **The durable fix**, as in `344` and the docstring: maintain a `type_agrees` flag at
   write time. Larger.

Whichever is chosen, `344`'s tests must still hold: a quiet space recovers its verdict,
and a new space scans at once.

## Measured (2026-11-26, read-only CloudWatch, production streams only)

Every `type agreement:` outcome line, grouped by space and outcome. The BORN STALE line is
paired with its "differs" line and counted once.

| space (role) | kind | outcome | before: runs / s | after: runs / s |
|---|---|---|---:|---:|
| main KG | frame | born stale | 0 / 0 | **5 / 1,045** |
| main KG | frame | timed out (300 s) | 1 / 300 | **2 / 600** |
| main KG | frame | absorbable | 1 / 194 | 0 / 0 |
| main KG | edge | timed out (300 s) | 1 / 300 | **2 / 600** |
| UW | edge | absorbable | 12 / 2,596 | 15 / 1,818 |
| UW | edge | born stale | 4 / 990 | 0 / 0 |
| UW | frame | absorbable | 17 / 242 | 15 / 476 |
| business KG | edge + frame | absorbable | 28 / 229 | 32 / 252 |
| **total** | | | **4,852 s** | **4,791 s** |

The two windows:
- **before:** `v0.0.104`, 2026-11-24 00:00 → 2026-11-25 21:20 UTC, **45.3 h**;
- **after:** `v0.0.106`, 2026-11-26 03:46 → 2026-11-27 ~02:00 UTC, **~22 h**.

What it shows:

- **The scan rate doubled, ~107 → ~216 s/h,** with about the same total in half the time.
- **On the main KG space every scan is wasted, and there are 6x as many.**
  - Before: 3 attempts in 45 h. 344's quiet test almost never passed, because a cycle took
    ~12 min and the space is never quiet that long.
  - After: 9 attempts in ~22 h, all of them born stale or timed out, 2,245 s for no usable
    verdict.
  - The frame attempts come 1.5-2.7 h apart: the 1 h born-stale backoff expires, then
    the first ~5-minute pause in writes passes the quiet test.
  - This is the hypothesis above, confirmed.
- **The UW and business KG spaces are another matter.** Their scans end ABSORBABLE: a
  usable verdict, until the next write. They now rescan about twice as often, for the
  same reason, but each scan does buy something. How long each verdict stays current, and
  so whether the doubling is worth paying, is not measured.
- **Only one task logs these lines** (one log stream). The maintenance job runs on one
  of the two tasks.

## Recommendation

**Option 1, quiet by time.**
- Require the token to be unchanged for at least `VG_TYPE_AGREEMENT_QUIET_S`, default
  1800 s, instead of for one cycle.
  - For a space whose last attempt was born stale or timed out, also require more than
    its own last `compute_ms`. A scan that took 274 s cannot succeed on a space that
    pauses for 5 minutes.
- **Expected effect:**
  - restores the before-349 behaviour on the main KG space (about 3 attempts in 45 h,
    or none);
  - halves the UW / business KG rescans.
- **Cost:** a quiet space gets its verdict back up to 30 min later.
- **Code:** `_not_quiet_yet` keeps the time it first saw the current token rather than only
  the token. In memory, as now.
- **Also:** wrap `_run_type_agreement_refresh`'s loop in `timed_spaces`, so `spaces=`
  shows this step per space.

## Fix (2026-11-26)

`_not_quiet_yet` (`edge_type_agreement.py`) now keeps, per `(space, kind)`, the token
and **when this process first saw it**. A space that already has a stored row rescans
only once that token has held for `VG_TYPE_AGREEMENT_QUIET_S` (default **1800 s**).
- A write restarts the clock.
- `0` gives the old one-cycle test.
- The clock is `_quiet_clock` (`time.monotonic`), in memory as before, so a restart
  restarts it.

**Unchanged:**
- a space with no stored row scans at once;
- a current verdict is skipped;
- the born-stale (1 h) and timeout (6 h) backoffs come first;
- `force` bypasses everything.

The extra condition on the last attempt's `compute_ms` is dropped. The refresh's scan
budget is 300 s (`REFRESH_TIMEOUT_MS`), so 30 min of quiet already exceeds any scan that
can finish.

`_run_type_agreement_refresh`'s loop now goes through `timed_spaces("type_agreement", …)`,
so the cycle line's `spaces=` carries `type_agreement[<space>]`.

Tests (`tests/unit/sparql_sql/test_type_agreement_waits_for_a_quiet_space.py`, with a fake
clock):
- a 5-minute pause is not quiet;
- a write during the wait restarts the clock;
- a space paused every 5 minutes for a simulated day is never scanned through the real
  `refresh_type_agreement`;
- `QUIET_S=0` is the old test;
- the default is 30 min.

The `344` tests now advance the clock by `QUIET_S` where they used to call twice. So does
`test_unprovable_agreement_is_not_rebought`'s recovery test.

**Control:** against the unfixed module, the three behaviour tests fail, including "a
5-minute pause passed as quiet".

## Verified on the vg test stack (2026-11-26)

`test_scripts/debug/_issue354_quiet_by_time_verify.py`, run in the rebuilt app container
on a scratch EC2 instance. It drives the real `refresh_type_agreement` on
`sp_lead_synth_10k` (excluded from the app's own maintenance job) with:
- real tokens, scans and stored rows;
- a fake clock, with cycles 5 minutes apart as on production.

A "write" inserts and deletes one row in the quad, edge and frame_slot tables, then
forces the statistics flush (`pg_stat_force_next_flush()`; an idle backend can otherwise
hold its counters ~10 s). That space has no write log, so its token is the derived
tables' own churn, and a quad-only write does not move it.

| cycle | fixed | old gate (control) |
|---|---|---|
| 0, written | wait (first sighting) | wait |
| 1, +5 min, no write | wait (300 of 1800 s) | **scans both** |
| 2, +5 min, written | wait | wait |
| 3, +5 min, no write | wait (300 of 1800 s) | **scans both** |
| 4, +30 min, no write | **scans both** (frame 35.6 s, edge 7.4 s, both agree) | current |
| 5, +5 min, no write | current | current |
| verdict | **PASS** | FAIL |

- **The fix:** the old gate scans at every 5-minute pause, which is production's pattern.
  The fixed gate waits out the 30 minutes, scans once, and then holds a current verdict.
- **The control** rebinds the old module's functions in the running process (the old
  source from `HEAD` before this change), and runs the same script.

## On production after the deploy: first 9.4 h (read 2026-11-28, read-only, deploy session)

`v0.0.107-prod`, task definition rev 101, rolled out 2026-11-28 ~03:20 UTC (tasks started 03:20-03:21 UTC); 2/2 tasks, serving clean.
Every `type agreement:` outcome line over the ~9.4 h since, production streams only:

| space (role) | kind | runs | total | per run | outcome |
|---|---|---:|---:|---:|---|
| main KG | edge + frame | **0** | 0 | - | never scanned |
| UW | edge | 5 | 1,298.9 s | 260 s | ABSORBABLE x5 |
| UW | frame | 5 | 246.3 s | 49 s | ABSORBABLE x5 |
| business KG | frame | 5 | 63.0 s | 13 s | ABSORBABLE x5 |
| business KG | edge | 5 | 27.9 s | 6 s | ABSORBABLE x5 |
| **total** | | **20** | **1,636 s** | | **~174 s/h** |

Against the two windows in "Measured" above, per hour:

| | before `349` | after `349` | after `354` |
|---|---:|---:|---:|
| main KG attempts | 3 in 45 h (0.07/h) | 9 in ~22 h (0.41/h) | **0 in 9.4 h** |
| born stale or timed out (all spaces) | 6 | 9 | **0** |
| UW edge runs | 0.35/h | 0.68/h | 0.53/h |
| business KG runs (edge + frame) | 0.62/h | 1.45/h | 1.06/h |
| scan time | ~107 s/h | ~216 s/h | **~174 s/h** |

- **The target is met.** The main KG space, whose every attempt was wasted, has not been
  scanned. That accounted for all 9 of the after-`349` born-stale or timed-out attempts,
  so "no scan ends born stale" follows from it: the UW and business KG scans were already
  all ABSORBABLE after `349`.
- **The forecast for UW and business KG was too optimistic.** Their rescans fell by about
  a quarter (0.68 → 0.53/h, 1.45 → 1.06/h), not by half. They go quiet for 30 min often
  enough. The UW scans came 1.5-3 h apart (04:33, 06:12, 08:04, 09:37, 12:37 UTC). Those
  verdicts are ABSORBABLE, so no born-stale backoff applies: the gaps are UW's own write
  pattern.
- **The UW edge scan costs more per run than before:** 260 s, against 121 s after `349` and
  216 s before (3.46 M rows). It is now the largest type-agreement cost, ~138 s/h, and
  why the total sits above the before-`349` level. Not explained yet: the cache state at
  the time of the scan is one candidate. Re-read after a few days before acting on it.
- **The window is short:** 9.4 h, 20 scans. Re-read at ~48 h for the per-run cost and the
  UW cadence.

**What remains is outside this issue.** Each UW scan buys a verdict that is usable until
the next write. Keeping it across writes that do not change type structure is option 3
above (a `type_agrees` flag maintained at write time). A longer `QUIET_S` would only trade
fewer rescans for a verdict that comes back later. Not opened as an issue: the cost
(~138 s/h, about 4 % of one core) does not justify it yet.

## On production after the deploy: 66.9 h (read 2026-11-30, read-only)

From the rollout (2026-11-28 03:20 UTC) to 2026-11-30 22:15 UTC, still task definition rev
101. Both tasks have run since 03:20-03:21 UTC without a restart, so the in-memory quiet
clocks were never reset. Every `type agreement:` line on the production streams: 109 lines.
Each BORN STALE line is paired with its "differs" line and counted once, which gives 107
scans.

| space (role) | kind | runs | per hour | total | per run min / med / max | outcome |
|---|---|---:|---:|---:|---|---|
| main KG | edge + frame | **0** | 0 | 0 | - | never scanned |
| UW | edge | 27 | 0.40 | 7,055 s | 98 / 268 / 293 s | ABSORBABLE x25, **BORN STALE x2** |
| UW | frame | 28 | 0.42 | 775 s | 15 / 25 / 58 s | ABSORBABLE x28 |
| business KG | frame | 26 | 0.39 | 350 s | 12 / 14 / 15 s | ABSORBABLE x26 |
| business KG | edge | 26 | 0.39 | 155 s | 5 / 6 / 7 s | ABSORBABLE x26 |
| **total** | | **107** | | **8,336 s** | | **~125 s/h** |

| per hour | before `349` | after `349` | after `354`, 9.4 h | after `354`, 66.9 h |
|---|---:|---:|---:|---:|
| main KG attempts | 0.07 | 0.41 | 0 | **0** |
| born stale or timed out (all spaces) | 0.13 | 0.41 | 0 | **0.03** |
| UW edge runs | 0.35 | 0.68 | 0.53 | **0.40** |
| UW frame runs | 0.38 | 0.68 | 0.53 | **0.42** |
| business KG runs (edge + frame) | 0.62 | 1.45 | 1.06 | **0.78** |
| scan time | ~107 s/h | ~216 s/h | ~174 s/h | **~125 s/h** |

- **The main KG result holds:** no scan in 66.9 h.
- **The 9.4 h window understated the cut on UW and business KG.** Over 67 h their rescans
  fell by 38-46 % against the after-`349` window, close to the "about half" this issue
  forecast, and only slightly above the before-`349` rates. The gaps between UW edge
  scans run 1.0 / 1.7 / 6.2 h (min / median / max); business KG edge 0.8 / 1.6 / 6.4 h.
- **Born stale is rare, but not gone.** UW edge was born stale twice (2026-11-28 22:29 and
  2026-11-30 11:21 UTC, scans of 271 s and 261 s). UW went quiet for 30 min, then a write
  landed during the 4.5-minute scan. Each costs one scan, then the 1 h backoff. That is
  0.03/h; it was 0.41/h after `349`.
- **The UW edge scan is 85 % of what is left:** ~105 s/h, at a median 268 s a run. The
  2026-11-26 after-`349` window measured a 121 s mean, while before `349` it was 216 s,
  and the rows only grew 3.46 M -> 3.54 M. Its fastest run here was 98 s, so the scan's
  cost depends on something besides size. The cache state is the obvious candidate, and
  it was not measured.
- **Scan time is ~125 s/h,** against ~216 after `349` and ~107 before: back to about the
  before-`349` level.

**Done for this issue.** What is left, UW edge's ~105 s/h, is the write-time flag
(option 3). Not opened as an issue at this cost (~3 % of one core).
