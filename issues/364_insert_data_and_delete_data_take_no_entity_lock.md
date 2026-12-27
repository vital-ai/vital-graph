# 364 — INSERT DATA and DELETE DATA take no entity lock

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

A SPARQL update takes entity (grouping) locks only for operations with a WHERE
clause. `INSERT DATA`, `DELETE DATA` and the graph operations (`CLEAR`, `DROP`,
`COPY`, `MOVE`, `ADD`) take none. They run unserialised against entity upserts
and entity-graph deletes, which do hold the entity lock.

That makes the `issues/173` corruption reachable through SPARQL. Example: a
client replaces a slot value with

    DELETE DATA { GRAPH <g> { <slot> :v "old" } } ;
    INSERT DATA { GRAPH <g> { <slot> :v "new" } }

while an entity upsert of the same entity writes `"other"`. The upsert deletes
`"old"` and inserts `"other"`. The `DELETE DATA` then matches nothing (or waits
on the upsert's row lock and finds the row gone), and the `INSERT DATA` still
succeeds. The slot ends with two values, `"other"` and `"new"`, for a
single-valued property. The same happens in the other order.

`issues/174` (archived) decided that ops with no WHERE "need no plan: their
subjects are already concrete and lockable". That is true. Nothing locks them.

## Evidence

All at HEAD.

- `vitalgraph/db/sparql_sql/emit_update.py:808-835`: `_modify_sql` appends an
  `UpdateLockPlan` to `plans_out`. It is the only producer.
  `_delete_where_sql` reaches it by rewriting to `_modify_sql` (`:974-975`).
- `emit_update.py:394-430`, `_dispatch_one`: the `UpdateDataInsert`,
  `UpdateDataDelete` and graph-op branches never receive `plans_out`.
- `vitalgraph/db/sparql_sql/sparql_sql_space_impl.py:3288-3289`:
  `execute_sparql_update` locks only from `gen.update_lock_plans`.
- `vitalgraph/db/sparql_sql/update_lock.py:131-132`: `acquire_update_locks`
  returns at once when there are no plans.
- A request that mixes ops (`INSERT DATA ; DELETE … WHERE …`) locks only the
  WHERE op's subjects.
- The pieces for a fix exist: `_concrete_subjects_from_update_ops`
  (`sparql_sql_space_impl.py:303-327`) already lists the concrete subjects of
  `INSERT DATA` / `DELETE DATA`, and `_groupings_for` (`update_lock.py:69`)
  maps a subject to its entity grouping via `hasKGGraphURI`.
- Detection only, after the fact: `issues/175` (archived) retracted a store
  constraint for single-valued predicates. Duplicates are found by
  `MaintenanceJob._run_single_valued_integrity` (`maintenance_job.py:1504`).

## Why it matters

The internal server code also writes through `execute_sparql_update`, and
external clients use `INSERT DATA` / `DELETE DATA` to edit KG data. Two values
on a single-valued property is the damage `issues/173` repaired in production:
one bad subject emptied a whole page of the entity listing and shifted sorted
pages. The lock that prevents it on the REST path is skipped here.

## Options

1. **Lock concrete subjects too.** In `execute_sparql_update`, before running
   the SQL, take `_concrete_subjects_from_update_ops(cr.update_ops)`, resolve
   them with `_groupings_for` (include any `hasKGGraphURI` triples the update
   itself inserts, as the change set does for WHERE plans), and lock them
   together with the WHERE-plan groupings in one sorted `lock_entities` call.
   Same savepoint and best-effort handling as today.
2. **Emit a plan for data ops.** Have `_dispatch_one` record a constants-only
   `UpdateLockPlan` for `INSERT DATA` / `DELETE DATA`. Same effect, keeps one
   lock path.
3. **Graph ops.** `CLEAR`/`DROP`/`MOVE` of a graph touch every entity in it.
   Locking each is unbounded. Decide separately: a per-graph lock that entity
   writes also take, or document that graph ops are not serialised.

1 or 2 closes the data-op case. 3 needs its own decision.

## Tests

- Integration, vg test stack: start an entity upsert transaction that holds
  the entity lock and has deleted the slot's old value. Run the
  `DELETE DATA ; INSERT DATA` update concurrently. Commit the upsert. Assert the
  slot has exactly one value. Fails on HEAD.
- Unit: an update with only `INSERT DATA` on a slot whose `hasKGGraphURI` is
  `<E>` takes the lock for `<E>`; a mixed update locks the union, sorted.
- Unit: `INSERT DATA` that itself writes `<f> hasKGGraphURI <E>` locks `<E>`
  for a subject that does not exist yet.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. Setup: an entity E created through REST, with one frame and one text slot
(the slot carries `hasKGGraphURI` E).

- **A** was a slow WHERE-bound update on the slot. Its subject resolves to E's
  grouping, and a cross join in its WHERE kept it running. Read-only polling of
  `pg_locks` showed A holding E's advisory key from t=15.6 s to t=58.7 s.
- While A held it, two more requests were fired:
  - **C**: `DELETE DATA { <slot> :v "nothing" } ; INSERT DATA { <slot> :v "fromC" }`.
  - **B**, the control: a WHERE-bound `DELETE/INSERT` on the same slot.
- **C** never appeared as a waiter. It returned `updated` at t=22.4 s, inside
  A's lock window.
- **B** appeared as a waiter on E's key from t=19 to t=31 s.

An earlier run had the same shape: C finished while A held the lock.

Side observation, which belongs to issue 369 rather than this one: B gave up
waiting after about 10.5 s. The log said "could not acquire grouping locks …
proceeding UNSERIALISED". B then returned `updated` at t=38.3 s, while A still
held the lock. This happened in both runs.
