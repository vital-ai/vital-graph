# 357 — The /objects update commits its delete outside its transaction

## Status: FIXED (uncommitted) 2026-12-13 — verified on the local dev stack, rebuilt

`db_ops.remove_rdf_quads_batch` now hands the caller's connection to
`SparqlSQLSpaceImpl.remove_rdf_quads_batch(..., connection=)`, which runs on it
instead of acquiring its own (as `add_rdf_quads_batch` already did).

- unit: `tests/unit/sparql_sql/test_remove_quads_honours_caller_transaction.py`
  (4; the 2 that pin the bug fail on the old code)
- integration, real Postgres (dev DB): `tests/integration/test_remove_quads_in_caller_transaction.py`
  — rollback after the delete keeps the quads, commit removes them, another
  connection does not see the delete before commit (3; rollback + visibility
  fail on the old code: 0 of 2 quads left after rollback)
- existing derived-table integration tests (edge / slot sort / prop sort): 31 pass
- end to end, `/objects` update -> searchable, 5 runs: **0.21 / 0.47 / 0.87 s**
  (was 7.49 / 9.51 / 10.76 s); create and delete unchanged.

## What

`ObjectsImpl.update_objects_batch` (`endpoint/impl/objects_impl.py:372-385`) is
written as "lock, read, delete, insert, in one transaction": it takes the entity
locks, re-reads the stored quads, then calls

    db_ops.remove_rdf_quads_batch(space_id, existing_quads, auto_commit=False, transaction=transaction)
    db_ops.add_rdf_quads_batch(space_id, new_quads, auto_commit=False, transaction=transaction)

The add honours the transaction. **The remove does not.** The `db_ops` wrapper
(`db/sparql_sql/sparql_sql_space_impl.py:698-702`) accepts `transaction` and
drops it:

    async def remove_rdf_quads_batch(self, space_id, quads, transaction=None, auto_commit=True):
        ...
        return await self._impl.remove_rdf_quads_batch(space_id, quads)

and the implementation (`:2575`) acquires its own pool connection and commits
the delete in its own transaction. Unchanged since `401974ef` (2026-03-09).

Same pattern, same wrapper: `objects_impl.py:128` (batch delete) and
`files_impl.py:285` (file delete). Those are delete-only, so the effect there
is only that the caller's transaction/rollback does not cover the delete.

## Consequences (update path)

1. **Not atomic.** The old quads are deleted and committed before the new ones
   are inserted. If the insert fails, the object is gone — the rollback undoes
   only the insert.
2. **Readers see the object missing** between the two commits.
3. **The entity lock does not cover the delete.** `lock_entities` is taken on the
   outer transaction's connection; the delete runs on another connection, so the
   race the lock exists for (issue 173's reasoning, applied to `/objects`) is
   open for the delete half.
4. **Index sync lags ~0-10 s after every update** (how it was found). The delete
   commit enqueues the subject; a consumer claims it; the insert commit bumps the
   row's generation, so `complete` finds the claim overtaken and leaves the row
   due — and nothing wakes a consumer until the 10 s sweep
   (`index_sync_worker.DEFAULT_SWEEP_SECONDS`).

## Evidence (local dev stack :8001, image 2026-12-10, no relevant change since)

`test_scripts/debug/_kgtype_objects_sync_lag.py`, 5 runs, lag after the write
returned until the index reflected it:

    create  -> vector row      min 0.14 / med 0.31 / max 0.65 s
    update  -> re-embedded     min 7.49 / med 9.51 / max 10.76 s
    update  -> FTS new text    min 7.45 / med 9.50 / max 10.75 s
    delete  -> row gone        min 0.01 / med 0.13 / max 0.44 s

Queue watch during one update (read-only psql on the queue table): the row was
claimed at +0.05 s, released unclaimed with `attempts = 0` and a higher
`generation` (a second enqueue after the claim, i.e. a second commit), and stayed
due until +4.15 s. A create leaves no row behind.

## Fix (proposed)

Pass the caller's connection through: the wrapper hands
`transaction.get_connection()` to `_impl.remove_rdf_quads_batch(..., connection=conn)`,
and the implementation uses it (its own `conn.transaction()` becomes a savepoint)
instead of acquiring from the pool — as `add_rdf_quads_batch` already does.

Tests (vg test stack, rebuilt):
- update where the insert fails (e.g. an injected error after the delete) leaves
  the original object intact;
- the queue sees exactly one commit per update: update-to-searchable lag drops to
  create's (sub-second), 5 runs;
- existing derived-table maintenance tests still pass
  (`tests/unit/sparql_sql/test_derived_table_maintenance.py`,
  `tests/integration/test_edge_table_sync_on_delete.py`, the slot/prop sort ones).

Separately worth a look: a consumer whose claim is overtaken could re-check for
due rows immediately instead of waiting for the sweep; with the fix above that
only matters for genuinely concurrent writers.
