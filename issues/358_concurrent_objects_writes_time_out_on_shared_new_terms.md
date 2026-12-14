# 358 — Concurrent /objects writes in one space time out on shared new terms (HTTP 500)

## Status: FIXED (uncommitted) 2026-12-13 — options 2 and 3, verified on the local dev stack, rebuilt

**What changed**
- `SparqlSQLSpaceImpl.precommit_terms` (+ `db_ops.precommit_terms`): a write's
  terms are inserted in a short transaction of their own; `/objects` create and
  update call it before opening their transaction (update: before the locks).
  The write's own `_ensure_terms` then finds them committed and waits for
  nothing.
- `_ensure_terms` reads which terms already exist (one `SELECT ... = ANY`) and
  inserts only the missing ones, and resolves each datatype once per call
  instead of one `SELECT datatype_id` round trip per typed literal. Both were
  inside every write's transaction before.
- `/objects` create/update: a lock timeout anywhere on the exception chain
  (SQLSTATE 55P03 or `EntityLockTimeout`) is a domain outcome — HTTP 200,
  `STORE_FAILED`, "nothing was written; retry" — not a 500.

**Evidence**
- Term step for a 200-object write (1,000 quads, 607 distinct terms), 5 runs:
  all-new 437/575/1,037 ms → **59/83/106 ms**; all existing 347/526/1,573 ms →
  **6/7/7 ms**.
- The failing batch (50 graphs incl. 10 × 300 types and 50 × 200 entities,
  200-object writes, 4 concurrent): before, 67 lock-wait samples on the term
  table, 121 s, and the first full load hit two 500s. After: 2 samples, **74 s**
  (2 runs), no failures; at 8 concurrent: 6 samples, 61 s, no failures, no
  lock timeouts logged.
- Tests: `tests/unit/test_objects_precommit_terms_and_lock_timeout.py` (5; all
  fail on the old code), `tests/integration/test_precommit_terms_removes_term_lock_wait.py`
  (3, real Postgres: an uncommitted new term makes a second writer hit 55P03;
  a pre-committed one makes it wait for nothing; idempotent). Related unit
  tests and ~80 integration files on the dev DB pass, except
  `test_edge_types_read_off_the_edge_table.py`, which fails the same way on HEAD
  without this change (environmental).

Not done: option 1 (moving `/objects` onto the bulk insert path).

## What

Four concurrent `POST /objects` calls into one space (different graphs, 200
objects each) failed with HTTP 500, `Error creating graph objects: Transaction
execution failed: canceling statement due to lock timeout`
(`add_rdf_quads_batch(...) failed` in the app log), twice in the first 50
graphs of a load.

Sampled `pg_stat_activity` during a reproduction (67 lock-wait samples, all
the same shape):

    waiting: INSERT INTO {space}_term (...) VALUES (...) ON CONFLICT ...   Lock:transactionid
    blocker: idle in transaction, xact open 3.0-6.6 s, last statement
             INSERT INTO {space}_rdf_quad (...) VALUES (...) ON CONFLICT ...

A new term inserted by an open transaction blocks every other transaction
inserting the same term text until the first commits. Two writes that share
any NEW literal (a type name, a common value) serialize on it; with write
transactions open for seconds, a queue of them passes `lock_timeout` (10 s on
the request pool, `sparql_sql_db_impl._request_lock_timeout_s`).

## Why the transactions are long

`/objects` create and update (`endpoint/impl/objects_impl.py:283, :383`) go
through `db_ops.add_rdf_quads_batch` → `SparqlSQLSpaceImpl.add_rdf_quads_batch`,
which inserts ONE STATEMENT PER QUAD (`conn.execute` in a loop; the statement
trigger fires per statement too), then the derived-table syncs — ~1,200
round trips for 200 objects, held open across event-loop stalls (the app logged
100-260 ms stalls during the load). The KG endpoints use the bulk path
(`add_rdf_quads_batch_bulk`, `captured_explicitly`), which this one does not.

## Why it matters

A shared space with many accounts writing at once (one types graph and one
data graph per account) is exactly the shape that shares new terms across
concurrent writes. A lock timeout surfaces as HTTP 500, not as a domain
outcome, and nothing retries it.

## Options

1. **Shorten the transaction**: route `/objects` writes through the bulk insert
   (`add_rdf_quads_batch_bulk` with `connection=`), as the KG write paths do.
2. **Take term inserts out of the write's transaction**: terms are
   content-addressed (`term_uuid` from the text), so inserting missing terms in
   a short transaction of their own BEFORE the quad transaction is idempotent;
   an aborted write leaves only unreferenced terms. Removes the cross-write
   wait entirely, whatever the write's length. Check the term GC story first.
3. **Report a lock timeout as a domain outcome** (HTTP 200, retryable status +
   message) rather than 500, consistently with the entity-lock paths.

1 is the smallest; 2 is the structural fix; 3 is independent and should
happen either way.

## Repro

`test_scripts/debug/_kgtype_scale_load.py --space <scratch> --graphs 50 --per 10
--big 10 --big-per 300 --data 50 --data-per 200 --concurrency 4` against the dev
stack, sampling `pg_stat_activity` joined to `pg_blocking_pids` every 0.5 s.
At 10 objects per write and 100 graphs: no lock waits.
