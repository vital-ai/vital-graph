# 372 — REST triple writes canonicalise typed-literal lexical forms, so one triple becomes two terms

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; the parse step reproduced offline 2026-12-21). Reproduced on the dev stack 2026-12-21.

## What

The same typed literal is stored with different text depending on how it was
written:

| written via | `"01"^^xsd:integer` stored as | term uuid |
|---|---|---|
| `POST /api/graphs/triples` (rdflib) | `1` | uuid(`1`) |
| N-Triples import (pyoxigraph), SPARQL `INSERT DATA` (Jena) | `01` | uuid(`01`) |

The term uuid hashes the text, so these are two different terms. RDF says
`"01"^^xsd:integer` and `"1"^^xsd:integer` are distinct terms (equal values).
Only the rdflib path rewrites the lexical form.

Consequences, all silent:

- A pattern constant `"01"^^xsd:integer` misses the REST-written row, and
  `"1"` misses the imported one. (`FILTER(?o = 1)` matches both, because it
  compares values, which hides the split.)
- `DELETE DATA` of the triple as the client wrote it deletes nothing if it was
  written through REST. `DELETE /triples` of an imported `"01"` misses too.
- `DISTINCT` / `GROUP BY` over REST-written data merge lexical forms that RDF
  treats as distinct terms.

VitalSigns-generated KG writes are unaffected in practice: they produce
canonical forms from Python values in the first place.

## Evidence

At HEAD:

- `endpoint/triples_endpoint.py:389-431` (`_quad_request_to_rdf_quads`, used by
  both `_add_triples` `:275` and `_delete_triples` `:347`) parses every term
  with `nquads_term_to_rdflib`.
- `utils/quad_format_utils.py:137-139`: a typed literal becomes
  `Literal(lexical, datatype=…)`. rdflib normalises at construction
  (`rdflib.NORMALIZE_LITERALS` is True; nothing in `vitalgraph/` sets it).
- The stored text is `str(term)`: `sparql_sql_space_impl.py:3758` (`_term_row`)
  and `:212` (`classify_term`).
- Import keeps pyoxigraph's lexical value (`endpoint/impl/data_import_impl.py`,
  `_classify_node`, `:198-235`). SPARQL UPDATE uses Jena's
  `getLiteralLexicalForm()` (`NodeSerializer.java:27`); `normalize_term_text`
  (`term_normalize.py:41-51`) only strips `_:` from blank nodes.

Offline, the HEAD `nquads_term_to_rdflib` against pyoxigraph's `Literal`
(rdflib 7.6.0, `NORMALIZE_LITERALS` True, pyoxigraph 0.5.12):

    lexical                 datatype         REST str(term)               pyoxigraph value
    '01'                    xsd:integer      '1'                          '01'
    ' 5 '                   xsd:integer      '5'                          ' 5 '
    '1'                     xsd:boolean      'true'                       '1'
    '1.0E6'                 xsd:double       '1000000.0'                  '1.0E6'
    '+7'                    xsd:integer      '7'                          '+7'
    '2024-01-01T00:00:00Z'  xsd:dateTime     '2024-01-01T00:00:00+00:00'  '2024-01-01T00:00:00Z'

The Jena side and the stored term rows were not checked on a running server.

## Evidence on the dev stack (2026-12-21)

Dev stack (:8001, image built from the working tree 2026-12-21 11:02 UTC), in
a scratch space created and deleted through the API, one graph with a uuid4
URI. The REST quads and the `INSERT DATA` from the Tests section below:

| subject | `ent:int` | `ent:bool` | `ent:dbl` |
|---|---|---|---|
| `urn:ent:rest` (`POST /api/graphs/triples`) | `1` | `true` | `1000000.0` |
| `urn:ent:sparql` (SPARQL `INSERT DATA`) | `01` | `1` | `1.0E6` |

- `?s <urn:ent:int> "01"^^xsd:integer` returns only `urn:ent:sparql`;
  `"1"^^xsd:integer` returns only `urn:ent:rest`.
- `FILTER(?o = 1)` returns both.
- `COUNT(DISTINCT ?o)` over `ent:int` is 2. Both subjects were written with `"01"`.
- Term table literal rows: `01`, `1` (integer), `1` (boolean), `1.0E6`,
  `1000000.0`, `true`.
- `DELETE DATA { <urn:ent:rest> <urn:ent:int> "01"^^xsd:integer }` answers
  200 `updated` and deletes nothing. The triple is still there as `"1"`.

## Why it matters

Identity depends on the write path. A space that is both imported and written
through REST (a normal lifecycle) holds duplicate terms for one value, and
exact-match reads and deletes silently miss half the data. `issues/157` fixed
the same class of split for the datatype; this is the lexical-form half.

## Options

1. **Preserve the client's lexical form on the REST path.** Build the literal
   so `str()` returns the original text: set `rdflib.NORMALIZE_LITERALS = False`
   at startup, or construct with `Literal(lexical, datatype=…,
   normalize=False)` in `nquads_term_to_rdflib`. Matches import and SPARQL.
   Smallest. Check other rdflib write paths (e.g. `/objects`) for the same
   construction.
2. **Canonicalise everywhere** (import, SPARQL, REST) to one canonical lexical
   form per datatype. This is D-entailment-like and changes stored data; it
   needs a migration of existing terms. Not recommended.

## Tests

- Unit: `nquads_term_to_rdflib('"01"^^<xsd:integer>')` stringifies to `01`
  (also `"1"^^xsd:boolean`, `"1.0E6"^^xsd:double`, `…Z` dateTime).
- Integration: write `"01"^^xsd:integer` once via `POST /triples` and once via
  `INSERT DATA`. Assert one term row with text `01`, and that a constant
  pattern returns both subjects.
