# 365 — SPARQL UPDATE does not maintain the graph catalog

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

SPARQL UPDATE is the "third writer" that `issues/116` says is detected but not
prevented. It lands quads without registering their graph, and its graph
operations ignore the `graph` catalog:

- `INSERT DATA { GRAPH <new> { … } }` (and `INSERT … WHERE`, `COPY`, `MOVE`,
  `ADD` into a new graph) writes quads into a graph the catalog does not list.
  `GET /api/graphs/graphs` does not show it.
- `CREATE GRAPH <g>` only upserts the graph URI as a term. No catalog row. The
  REST create (`PUT /api/graphs/graph`) inserts one.
- `DROP GRAPH <g>` deletes the quads and leaves the catalog row. The REST drop
  (`DELETE /api/graphs/graph`) deletes both. Same verb, two results.

`issues/116` does not name SPARQL UPDATE. This is that writer.

## Evidence

All at HEAD.

- `vitalgraph/db/sparql_sql/sparql_sql_space_impl.py`: registration runs only
  in `add_rdf_quad` (`:1428`), `add_rdf_quads_batch` (`:1713`) and
  `add_rdf_quads_batch_bulk` (`:1917`), all via `_ensure_graphs_registered`
  (`:1239`).
- `execute_sparql_update` (`sparql_sql_space_impl.py:3201-3542`) contains no call
  to `_ensure_graphs_registered` or `register_graphs_from_data`.
- `list_graphs` reads only the catalog (`sparql_sql_space_impl.py:1368-1377`).
- `emit_update.py:1167-1172`, `_create_sql`: CREATE emits `_term_upsert` only.
- `emit_update.py:1160-1164`, `_drop_sql`: DROP is CLEAR; it deletes quads only.
- REST drop deletes the catalog row: `sparql_sql_space_impl.py:1342-1345`.
  REST create inserts it: `:1291-1300`.

A side effect through the graph-list counts: `_SparqlSQLGraphsAdapter.list_graphs`
(`sparql_sql_space_impl.py:465-484`) uses the whole quad table's estimate as the
count when the catalog lists exactly one graph, on the grounds that every quad
belongs to it. Quads that SPARQL wrote into an unlisted graph break that, so the
one listed graph shows their count too.

## Secondary: the registration watch reports the default graph

`MaintenanceJob._run_graph_registration_check` (`maintenance_job.py:1742`)
reports any quad context with no catalog row. Its query
(`maintenance_job.py:1770-1779`) has no carve-out for the default graph.
Registration deliberately never catalogs it: `register_graphs_from_data`
filters `tm.term_text <> 'urn:default'` (`graph_registry.py:50`), and
`_ensure_graphs_registered` drops `is_default_graph` URIs
(`sparql_sql_space_impl.py:1269`). So any space with data in the default graph
(SPARQL without `GRAPH`, which lands in `urn:default`) is reported as
"Unregistered graph" every time the watch runs. A false alarm that never clears
hides the real finding the watch exists for. The fix is one `WHERE` clause:
skip `DEFAULT_GRAPH_URI`, as the two registration paths do.

## Why it matters

Graph listings are how the UI and clients find data. Data written by SPARQL is
queryable by URI but invisible in every list. `CREATE GRAPH` appears to succeed
and creates nothing a list can see. `DROP GRAPH` leaves a ghost entry with zero
triples. The detector reports these after the fact, and is already noisy
because of the default-graph case above.

## Options

1. **Register in the update's transaction.** After `conn.execute(sql)` in
   `execute_sparql_update`, register the target graphs. For concrete `GRAPH`
   URIs in INSERT DATA / templates / COPY / MOVE / ADD, the URIs are known from
   the ops, like `_cleared_graphs_from_update_ops` already does for CLEAR/DROP.
   For a variable graph in a template, derive from the data
   (`register_graphs_from_data`, scoped if possible). Skip the default graph.
2. **Map CREATE and DROP onto the catalog.** `CREATE GRAPH` inserts the catalog
   row (`ON CONFLICT DO NOTHING`; non-SILENT CREATE of an existing graph may
   then fail, as the spec allows). `DROP GRAPH` / `DROP ALL` / `DROP NAMED` also
   delete the catalog rows. `CLEAR` keeps them, matching the REST `clear_graph`.
3. **Fix the watch's default-graph carve-out** independently. It is one line.

Do not register from a sweep (`issues/116` "Not to do").

## Tests

- Integration, vg test stack: `INSERT DATA { GRAPH <urn:t:fresh> {…} }` via
  `/sparql/update`, then `GET /api/graphs/graphs` lists `urn:t:fresh`. Fails on
  HEAD.
- `CREATE GRAPH <urn:t:made>` then list: present.
- REST create `urn:t:rest`, then `DROP GRAPH <urn:t:rest>` via SPARQL, then
  list: absent. `CLEAR GRAPH` instead: still present.
- `tests/integration/test_graph_registration_check.py`: a space with quads only
  in `urn:default` is not reported.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. Graph listings via `GET /api/graphs/graphs`:

- **INSERT DATA into a new graph.** The graph was not listed, though `ASK` on it
  returned true.
- **`CREATE GRAPH`.** The new graph was not listed.
- **REST create, then SPARQL `DROP GRAPH`.** The graph was still listed with 0
  triples. Its entry showed `triple_count: 86`, the whole space's quad
  estimate: the single-listed-graph side effect described above.
- **REST create, then SPARQL `CLEAR GRAPH`** (control). Still listed, as
  intended.
