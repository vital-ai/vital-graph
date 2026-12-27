# 368 — Multi-operation SPARQL updates are planned before any operation runs

## Status: OPEN — reproduced on the dev stack 2026-12-21 (both the empty-WHERE and the stale edge-table shapes). Found 2026-12-19 by code reading.

## What

A request like `op1 ; op2` is compiled to SQL in full before any of it
executes. Anything the generator decides by reading the database for op 2
reflects the state before the request, not the state after op 1. So op 2 can
miss what op 1 wrote:

- **Its WHERE can be compiled empty.** A required constant that resolves to no
  term makes a purely conjunctive WHERE `1 = 0`. If op 1 creates that term, op 2
  still gets `1 = 0`.

      INSERT DATA { GRAPH <g> { <s> <newp> "v" } } ;
      DELETE { GRAPH <g> { ?s <newp> ?o } } WHERE { GRAPH <g> { ?s <newp> ?o } }

  Spec: the graph ends empty. Feared: the triple survives.
- **Its WHERE can read stale derived tables.** The WHERE may be rewritten to
  read `{space}_edge` instead of the quads. Op 1's edges reach the edge table
  only after the whole SQL string has run, so op 2 reads the pre-request edge
  rows.
- **Its lock probe runs before op 1.** Subjects that op 1 creates and op 2
  touches are not locked.

SPARQL 1.1 Update §2.2 says the operations of a request run in order, each
seeing the effects of the ones before.

## Evidence

All at HEAD.

- `emit_update.py:374-379` (`update_to_sql`): loops the ops, awaits each
  generator, and joins the SQL with `;`. No SQL runs in the loop.
- `sparql_sql_space_impl.py:3222`: `generate_sql` runs before the transaction
  opens (`:3254`). The whole string runs once at `:3315`.
- `emit_update.py:781`: each op's WHERE goes through the normal query
  generator (`generate_sql`), so it gets the same database-driven decisions as a
  query.
- `generator.py:2025-2119`: the empty-constant short circuit. A required
  constant missing from the term table, in a conjunctive plan, adds a `1 = 0`
  constraint.
- `generator.py:1859-1936`: `ensure_edge_table` and `rewrite_edge_table` apply
  to an update's WHERE too. Only the edge-type absorb guard is turned off for
  updates (`:1916-1934`).
- `sparql_sql_space_impl.py:3324-3337`: the edge-table sync for concrete
  subjects runs after `conn.execute(sql)`, i.e. after every op.
- `update_lock.py:134-141`: `acquire_update_locks` probes every op's WHERE in one
  pass, before any op runs.

**Why tests pass.** `_term_cache` (`generator.py:266`) keeps every constant the
process has ever resolved. Term uuids are deterministic, so a cached value is
still right after a re-insert. Only a constant new to the process takes the
uncached path. The DAWG multi-op cases (`insert-05a`, `insert-where-same-bnode`)
reuse URIs, and the DAWG harness runs update SQL outside
`execute_sparql_update`. A probe must use fresh URIs (a new `uuid4().hex` per
run).

## Evidence on the dev stack (2026-12-21)

Dev server on :8001, a scratch space, a fresh `uuid4().hex` in every URI on
every run. All requests below returned `UPDATED`.

- **Empty WHERE.** `INSERT DATA { GRAPH <g> { <s> <p> <o> } } ; DELETE { GRAPH
  <g> { ?s <p> ?o } } WHERE { GRAPH <g> { ?s <p> ?o } }`: the triple survives,
  3 runs of 3. The same two ops as two requests: graph empty. With `<p>`, `<o>`
  and the graph IRI created by an earlier request: graph empty (correct). With
  the terms pre-created but the graph IRI new: the triple survives, so a new
  GRAPH IRI is enough on its own.
- **Stale edge table.** Op 1 inserts an `Edge_hasKGRelation` `<e1>` with source
  `<a>` and destination `<b>`; op 2 inserts `<a> <linked> ?d` from a WHERE over
  `hasEdgeSource <a>` / `hasEdgeDestination ?d`. The `linked` triple is never
  written, **even when `<a>`, both edge predicates and the graph were created by
  an earlier request**, so this is not only constant resolution. As two
  requests: written.
- **A later op that should insert inserts nothing.** `INSERT DATA { … <x1> <p> 1
  . <x2> <p> 2 . <x1> <r> 9 } ; INSERT { ?s <q> ?o } WHERE { ?s <p> ?x OPTIONAL
  { ?s <r> ?o } }` with fresh `<p>`/`<r>`: success, and no `<x1> <q> 9`.

## Why it matters

Silent and against the spec. A later operation deletes or inserts the wrong
thing, and the request reports success. It needs a multi-op request whose later
WHERE depends on a term or edge only the earlier op creates. That is a normal
shape for "create, then link" scripts.

## Options

1. **Generate and execute op by op inside the one transaction.** The emitter
   already builds per-op strings before joining them. Generate op N after op
   N-1 has run, on the same connection, then probe locks for op N. Atomicity is
   unchanged. Also run the edge-table sync between ops, or skip the edge
   rewrite for op ≥ 2. This is the real fix.
2. **Cheaper stop-gap.** For op ≥ 2 of a multi-op request, turn off the
   `1 = 0` / provably-empty short circuits and the derived-table rewrites. The
   lock gap stays.

## Tests

- Integration, through `execute_sparql_update`, with fresh URIs: op 1 inserts a
  triple with a new predicate, op 2 deletes by a WHERE on it. Assert the graph
  is empty. Control: the same two ops as two requests.
- Same for an edge: op 1 inserts an `Edge_hasKGRelation` with source and
  destination; op 2 inserts a triple from a WHERE over `hasEdgeSource` /
  `hasEdgeDestination`. Assert the triple exists.
- Clear `_term_cache` in the test, or use fresh URIs, so the cache cannot mask
  the defect.
