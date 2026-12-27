# 362 — INSERT-template blank nodes are one node for every solution

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

A blank node in an INSERT template must be a fresh node for each solution of
the WHERE (SPARQL 1.1 Update §3.1.3, which follows CONSTRUCT, Query §16.2).
Here it becomes one fixed term, shared by every solution.

    INSERT { ?s :addr _:a . _:a :city ?c } WHERE { ?s :city ?c }

With two people in Oslo and Lima, the spec gives two address nodes, one city
each. The code writes one address node, linked from both people and carrying
both cities.

Template lists are worse. `INSERT { ?s :p (?x ?y) } WHERE { … }` expands to
blank-node list cells. Every solution writes its `rdf:first` / `rdf:rest` onto
the same cells, so one cell ends up with several `rdf:first` values. The list
is no longer a list.

The sharing also crosses requests. Updates are compiled through a cache keyed
by the update text with its IRIs replaced by placeholders. A cache hit reuses
the parsed blank-node labels. So re-running the same update, or running one
that differs only in its IRIs, writes into the same blank node again. (Whether
Jena gives a fresh label on a cache miss was not checked; the within-request
sharing does not depend on it.)

## Evidence

`vitalgraph/db/sparql_sql/emit_update.py` (HEAD):

- `_node_to_uuid_expr` (`:312-333`) handles only `VarNode` specially. A
  `BNodeNode` gets type `'B'` (`_node_type`, `:194-195`) and goes to
  `_term_uuid_subquery`, which returns a constant deterministic uuid for any
  non-literal (`:243-246`).
- `_insert_from_bindings` (`:1083`) puts that constant in the SELECT over
  `_upd_bindings`, so every binding row gets the same node.
- The template term upsert (`:844-860`) writes the label as one term.

Rendered offline for `?s :addr _:a`: the object column is the literal
`'ef18…'::uuid` in `SELECT … FROM _upd_bindings b`, the same for every row.

The other paths already do this right:

- INSERT DATA rewrites labels per request with a random salt
  (`_freshen_insert_data_bnodes`, `:443-470`, called at `:535`).
- CONSTRUCT allocates fresh blank nodes per solution
  (`vitalgraph/db/sparql_sql/construct.py:54`, `:87`).

Cross-request sharing: `execute_sparql_update` compiles through
`_compile_cache` (`vitalgraph/db/sparql_sql/sparql_sql_space_impl.py:3209`).
`SparqlCompileCache` (`vitalgraph/db/sparql_sql/compile_cache.py`) replaces
every `<IRI>` with a placeholder, hashes the text, and returns the cached
compile result on a hit, blank-node labels included.

No test covers it. The DAWG cases with template blank nodes
(`delete-insert-07`, `07b`, `08`) are negative syntax tests (a blank node in a
DELETE template), so none of them runs an INSERT template with one.

## Why it matters

Any update that builds structure with blank nodes per match (an address, a
measurement, a list) silently merges all matches into one node, and later runs
keep adding to it. The data is wrong and nothing reports an error.

## Options

1. Give each blank-node label a per-row value in `_node_to_uuid_expr`: e.g.
   `vitalgraph_term_uuid(<label> || <request salt> || <row id>, 'B', NULL, NULL)`
   with a row id added to `_upd_bindings` (e.g. `row_number()`), plus a matching
   term upsert per row. The same label within one solution must stay one node.
2. Apply the INSERT DATA salt (`_freshen_insert_data_bnodes`) to template
   labels after the compile-cache lookup. Fixes cross-request sharing only;
   still needs 1 for per-solution freshness.

## Tests

- Unit: `_insert_from_bindings` for a template with a blank node does not emit
  a constant uuid for it; two uses of one label in one template resolve to the
  same per-row expression.
- Integration: two subjects with `:city`, run the update above, then
  `SELECT (COUNT(DISTINCT ?a) AS ?n) WHERE { ?s :addr ?a }` returns 2, and each
  node has one `:city`. Run it again: 4 nodes.
- Integration: a template list over two solutions gives two well-formed lists
  (each cell has exactly one `rdf:first` and one `rdf:rest`).

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. The update in "What", over two subjects (Oslo, Lima):

- **Within one request.** `COUNT(DISTINCT ?a)` was 1, and that one node had both
  cities.
- **Run again.** Still 1 node; nothing new was created.
- **Across requests.** The same update shape with different IRIs, in a
  different graph, wrote the **same** blank node. Both graphs' `:addr`
  pointed to the same node id. The compile-cache reuse described above is live.
- **Template list.** `INSERT { ?s :l (?x ?y) } WHERE { … }` over 2 solutions
  gave 2 cells, each with 2 `rdf:first` values ("1 3" and "2 4").
