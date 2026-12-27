# 370 — RDF-star triple terms are stored as fake IRIs instead of being refused

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading). Reproduced on the dev stack 2026-12-21: SPARQL UPDATE and JSONL import both store the fake IRI, queries over it give silent wrong answers, and the export does not re-import.

## What

RDF 1.2 triple terms (`<<( s p o )>>`) are not supported. They should be
refused. Instead, three write paths turn one into a URI term and store it
without an error:

- **SPARQL UPDATE** (`INSERT DATA` and friends). The term is stored as a
  `term_type='U'` row whose `term_text` is the triple's text. The only signal
  is one WARNING line, `Unknown node type: unknown`. The response reports
  success.
- **JSONL quads import** and **vital-block import**. `<<( <urn:a> <urn:b>
  <urn:c> )>>` is stored as the IRI `<( <urn:a> <urn:b> <urn:c> )>`: the text
  is also mangled, losing one `<` and one `>`.

N-Triples / N-Quads import does not store it; it fails (see the end of
Evidence and `issues/375`).

## Evidence

Neither parser rejects RDF 1.2 syntax. pyoxigraph 0.5.12 (offline, re-run
2026-12-21) parses `<urn:s> <urn:p> <<( <urn:a> <urn:b> <urn:c> )>> .` and
returns a `pyoxigraph.Triple` object. The sidecar is on Jena 6.0.0
(`vitalgraph-jena-sidecar/pom.xml:19`), whose default ARQ syntax includes
SPARQL 1.2 triple terms; that part is inferred, not run.

Every layer below the parser treats an unknown term kind as a URI, and none
raises:

| site | code at HEAD | result |
|---|---|---|
| sidecar `NodeSerializer.serialize` | `vitalgraph-jena-sidecar/.../serializer/NodeSerializer.java:43-46` | no branch for a triple node: `{"type": "unknown", "value": node.toString()}` |
| `map_node` | `vitalgraph/db/jena_sparql/jena_ast_mapper.py:179-181` | `logger.warning("Unknown node type")`, then `URINode(value=...)` |
| `emit_update._node_type` | `vitalgraph/db/sparql_sql/emit_update.py:188-196` | default `return "U"` |
| `_parse_nquads_term_typed` (JSONL, vital-block) | `vitalgraph/endpoint/impl/data_import_impl.py:344-349` | the text starts with `<` and ends with `>`, so the URI branch strips one character from each end and returns `'U'` |
| `classify_term` (rdflib write path) | `vitalgraph/db/sparql_sql/sparql_sql_space_impl.py:219-220` | `else: term_type = 'U'`. rdflib has no triple-term class, so this one is latent |

The mapper's union `RDFNode = Union[VarNode, URINode, LiteralNode, BNodeNode]`
(`vitalgraph/db/jena_sparql/jena_types.py:44`) has no place for a triple term.

Offline checks against HEAD (2026-12-21):

    map_node({"type": "unknown", "value": "<<( <urn:a> <urn:b> <urn:c> )>>"})
        -> URINode(value='<<( <urn:a> <urn:b> <urn:c> )>>'), and _node_type -> 'U'
    _parse_nquads_term_typed('<<( <urn:a> <urn:b> <urn:c> )>>')
        -> ('<( <urn:a> <urn:b> <urn:c> )>', 'U', None, None)

The exact `toString()` text Jena produces for a triple node was not captured.

The term table's `CHECK (term_type IN ('U', 'L', 'B', 'G'))`
(`vitalgraph/db/sparql_sql/sparql_sql_schema.py:1056`) is not a backstop: by
the time a row is written it is already a well-formed `'U'` row.
`check_uri` (`vitalgraph/db/sparql_sql/uri_limit.py:42-51`) checks only length,
so a triple term over 1,024 bytes is refused as `UriTooLong`, with a message
calling it a URI.

Once stored, the fake IRI:
- is returned by SELECT as `{"type": "uri", ...}`
  (`vitalgraph/db/sparql_sql/sql_type_binding.py:276-277`), not the SPARQL 1.2
  `"triple"` type;
- exports as `<<<( ... )>>>` (`'<' || term_text || '>'`,
  `vitalgraph/db/sparql_sql/bulk_export.py:435`; `f"<{text}>"`,
  `vitalgraph/endpoint/impl/data_export_impl.py:84`). pyoxigraph refuses that
  line on re-import (offline): "The object of a triple must be an IRI, a blank
  node or a literal".

N-Triples import: after `issues/359`'s fix, `_classify_node` sends a `Triple`
to its URI branch, which reads `node.value` (`data_import_impl.py:279`).
Offline: `AttributeError: 'pyoxigraph.Triple' object has no attribute 'value'`.
Loud, but the message names nothing useful and it comes after the destructive
step (`issues/375`).

## Why it matters

This is a write. The bad term becomes part of the dataset, is served back as
an IRI, and makes the space's export fail to re-import. A round trip of a
constant triple term (insert it, then query for the same constant) probably
matches, because both sides become the same fake IRI. That is the test someone
would write first, so it would hide the defect. A pattern with variables
inside a triple term (`<<( ?s :p ?o )>>`) becomes a constant URI containing
`?s` and returns no rows with no error (inferred).

Exposure is small: a user must send RDF 1.2 syntax, or a foreign file. But
the expected outcome for an unsupported construct is a refusal, and nothing
refuses.

## Options

1. **Refuse at the mapper.** `map_node` raises on any node type it does not
   know, naming the type and value, as a refusal (HTTP 200 body, not a 500).
   Query and update both go through it, so this one change closes SPARQL.
2. **Refuse in the importers.** `_parse_nquads_term_typed` rejects a term
   starting `<<(` instead of falling into the URI branch. `_classify_node`
   raises a named error for a `Triple` ("RDF 1.2 triple term; not supported")
   with the line or triple number. Do it before anything destructive
   (`issues/375`).
3. **Optional backstops.** `_node_type` and `classify_term` raise instead of
   defaulting to `'U'`.

Building real support (a `'T'` term type plus a side table of component
uuids) is not recommended without a caller.

## Tests

None today touch triple terms.

- Unit: `map_node({"type": "unknown", ...})` raises.
- Unit: `_parse_nquads_term_typed('<<( <urn:a> <urn:b> <urn:c> )>>')` raises.
- Unit: `_classify_node` on a parsed `Triple` raises a named error.
- Wire the W3C `sparql12` triple-term syntax tests
  (`tests/conformance/dawg_data/sparql/sparql12/`) as "parses, refused on
  execute". The corpus is on disk but no runner lists a `sparql12` category.
- Vg test stack, not yet run: capture what the sidecar sends for
  `<<( <urn:a> <urn:b> <urn:c> )>>` in a query and an update; `INSERT DATA`
  one and check the term table, the response and the log; export the graph and
  re-import it.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, `:8001`, sidecar `:7070`), image built 2026-12-21
11:02 UTC from the working tree, including another session's uncommitted
changes. One scratch space, deleted afterwards.

- **What the sidecar sends.** All five forms compile with `ok: true`. A triple
  term arrives as `{"type": "unknown", "value": "<<( urn:a urn:b urn:c )>>"}`.
  Jena's `toString()` writes the IRIs **without** angle brackets (the
  offline checks above assumed `<<( <urn:a> <urn:b> <urn:c> )>>`). `<< s p o >>`
  is expanded to a reifier (a blank node in an update, a variable in a query)
  plus `rdf:reifies` and the triple term.
- **SPARQL UPDATE.** `INSERT DATA { GRAPH <g> { << <urn:a> <urn:b> <urn:c> >>
  <urn:src> <urn:x> } }` returns HTTP 200 `{"success": true, "status":
  "updated", "message": "Update executed successfully"}` and writes 2 quads.
  The term table gains `U | <<( urn:a urn:b urn:c )>>`. The only signal is one
  log line, `jena_ast_mapper - map_node - WARNING - Unknown node type:
  unknown`. Same result for the reification form with `urn:knows`.
- **Queries.**
  - A constant triple term matches (1 row), so the round trip hides the
    defect, as predicted.
  - `<<( ?s <urn:b> ?o )>>` returns `[]` with no error.
  - `?r rdf:reifies ?t` binds `?t` as `{"type": "uri"}`, and `isIRI(?t)` is
    true.
  - `FILTER(isTRIPLE(?o))` is **silently dropped**: it returns every object in
    the graph, the same rows as with no FILTER.
  - `SUBJECT(?t)` returns one row with the column unbound.
- **JSONL import.** A line with `"o": "<<( <urn:a> <urn:b> <urn:c> )>>"`
  completes and stores `U | <( <urn:a> <urn:b> <urn:c> )>`, which SELECT
  returns as `type: uri`.
- **N-Triples import** fails with `'pyoxigraph.Triple' object has no attribute
  'value'` after the destructive step (`issues/375`).
- **Export.** The export job writes `_:b… <…#reifies> <<<( urn:a urn:b urn:c
  )>>> .`. Re-importing that file through the job API fails: `Parser error at
  line 1 between columns 107 and 109: The object of a triple must be an IRI, a
  blank node or a literal`, 0 quads.
