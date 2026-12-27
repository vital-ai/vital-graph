# 369 — Update serialisation silently falls back to no locks on lock timeout or deadlock

## Status: OPEN — reproduced on the dev stack 2026-12-21 (lost increments after the lock-timeout fallback). Found 2026-12-19 by code reading. The self-deadlock across passes was not probed.

## What

A WHERE-bound SPARQL update takes grouping locks (advisory xact locks on the
same entity keys entity upsert uses) before it runs. If taking them fails for
any reason (lock timeout, the per-request lock budget, an advisory-lock
deadlock) the savepoint is rolled back and the update **runs with no locks at
all**. Rolling back the savepoint drops every lock taken so far, so it is
all-or-nothing. The only trace is a WARNING.

This was a deliberate choice (`issues/174`: availability over serialisation,
after a production rollout hit it). But the protection disappears exactly when
it is needed: under contention.

Without the lock, READ COMMITTED plus the pre-materialised binding table gives
the classic lost update:

    T1, T2:  DELETE { <c> :n ?o } INSERT { <c> :n ?v }
             WHERE { <c> :n ?o BIND(?o + 1 AS ?v) }
    Both bind ?o = 5. T1 deletes 5, inserts 6, commits.
    T2's DELETE re-checks the row, finds it gone, deletes nothing.
    T2 inserts 6, which hits ON CONFLICT DO NOTHING.
    Final value: 6, not 7.

If the new values differ (a timestamp, a UUID), the result is two values on a
single-valued property: the `issues/173` shape.

The lock loop can also deadlock against itself. Each pass locks its new keys in
sorted order, but the union over passes is not sorted: pass 2 can take a key
that sorts before one pass 1 already holds. Two multi-pass updates can then
deadlock; PostgreSQL aborts one, and that one proceeds unlocked.

## Evidence

All at HEAD.

- `sparql_sql_space_impl.py:3283-3304`: `acquire_update_locks` inside a
  savepoint; any exception rolls the savepoint back and logs
  `proceeding UNSERIALISED against concurrent entity and frame writes`. The
  update SQL then runs at `:3315`.
- `update_lock.py:134-147`: up to `MAX_PASSES = 3` passes; each pass calls
  `lock_entities(conn, sorted(new))` for that pass's new keys only.
- Wait limits: request-pool `lock_timeout` (`sparql_sql_db_impl.py:40`,
  `:107-108`) and `entity_lock.entity_lock_budget_s` (`entity_lock.py:71`,
  `VITALGRAPH_ENTITY_LOCK_BUDGET_S`).
- `tests/integration/test_update_lock_fallback_can_proceed.py` (`:38`, `:61`,
  `:93`) pins the fallback as intended behaviour. No test runs concurrent
  increments and checks the final value.

Data-only operations (`INSERT DATA`, `DELETE DATA`, graph ops) take no lock at
all (only `_modify_sql` adds a lock plan, `emit_update.py:808-830`). That is a
related gap, not this one.

## Evidence on the dev stack (2026-12-21)

Dev server on :8001 with default settings (`lock_timeout` 10 s), a scratch
space, a fresh `uuid4().hex` per run, increment update as above on a counter
seeded to 0.

- **Lock path working: no loss.** 4 workers × 3 increments → 12; 8 × 3 → 24;
  all `UPDATED`, no fallback WARNING.
- **Lock timeout forced inside the space** (no server change): one increment
  whose WHERE also counts a large cross product of the space's own filler rows,
  so it holds the grouping lock on the counter for 20-40 s; 6 plain increments
  start 3 s later. Every request returned `UPDATED`.
  - run A: 6 × `could not acquire grouping locks … proceeding UNSERIALISED`
    (`entity lock not acquired after 10.2-10.8s`); final value **1**, expected 7.
    The slow update lost its own increment too: it bound `?o = 0` before the
    others committed, its DELETE then matched nothing and its INSERT of `1` hit
    ON CONFLICT DO NOTHING.
  - run B: 1 × UNSERIALISED; final **6**, expected 7.
- **The fallback also fired with no forcing**: 8 × 3 increments on a heavily
  loaded host gave 4 × UNSERIALISED and a final value of 21. The client gave up
  on one request, so the number of increments that committed is not known
  exactly (between 21 and 24).
- Final value always a single row: the loss is silent, not a second value.

## Why it matters

Lost writes are silent. Every request returns success. Concurrent updates to the
same entity are a normal load shape, and they are the case where lock waits get
long enough to time out.

## Options

1. **Fail instead of degrading.** On lock failure, return a retryable domain
   outcome (HTTP 200, `STORE_FAILED`, "not written; retry"), as `/objects` does
   for a lock timeout (`issues/358`). The client retries. This reverses the
   `issues/174` choice, so decide it explicitly.
2. **Retry the acquisition** (with backoff) a bounded number of times before
   either failing or degrading. Fewer failures, same end state when it gives up.
3. **Lock in one global order.** On each new pass, if a new key sorts before a
   held one, roll back the savepoint and re-take the whole union in sorted
   order. Removes the self-deadlock whatever is chosen above.
4. Keep the fallback but make it measurable: a counter, and an ERROR rather than
   a WARNING. Smallest; does not stop lost writes.

## Tests

- Concurrent increment: seed `<c> :n 0`, run 20 concurrent increment updates
  through `execute_sparql_update`. Assert one row, value 20.
- The same with the lock forced to fail (tiny `VITALGRAPH_ENTITY_LOCK_BUDGET_S`
  and `lock_timeout`). Today this should show the loss; after the fix it should
  show retryable failures and no lost write.
- Unit: two plans whose pass-2 keys sort before pass-1 keys; assert the final
  lock order is globally sorted.
