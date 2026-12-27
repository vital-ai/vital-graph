# 374 — IRIs with characters N-Triples excludes are stored, and break the export round trip

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading). Reproduced on the dev stack 2026-12-21.

## What

An IRI containing a character that the N-Triples `IRIREF` production excludes
(for example a space) is accepted and stored by the REST quad write and by the
JSONL and vital-block imports. Both exporters then write it raw between `<` and
`>`. The exported file cannot be re-imported: pyoxigraph refuses the line, and
the import fails.

`IRIREF` excludes `<>"{}|^`\` and every code point up to U+0020.

## Evidence

Offline, against HEAD (2026-12-21):

    nquads_term_to_rdflib('<http://x/a b>', ...)  -> URIRef('http://x/a b')
        (rdflib logs a WARNING: "does not look like a valid URI, trying to
        serialize this will break")
    classify_term(URIRef('http://x/a b'), {})     -> (..., 'http://x/a b', 'U', None, None)
    _parse_nquads_term_typed('<http://x/a b>')    -> ('http://x/a b', 'U', None, None)
    check_uri('http://x/a b')                     -> no error
    _format_term_nt('http://x/a b', 'U', None)    -> '<http://x/a b>'
    pyoxigraph parse of '<http://x/a b> <urn:p> "v" .'
        -> SyntaxError: Invalid IRI code point ' '

Write side:
- `POST /api/graphs/triples` converts each quad term with
  `nquads_term_to_rdflib` (`vitalgraph/endpoint/triples_endpoint.py:419-427`)
  and writes through `add_rdf_quads_batch` (`:286`).
- JSONL quads and vital-block imports parse terms with
  `_parse_nquads_term_typed`, whose URI branch keeps whatever is between the
  brackets (`vitalgraph/endpoint/impl/data_import_impl.py:344-349`).
- The only IRI check on any write path is `check_uri`
  (`vitalgraph/db/sparql_sql/uri_limit.py:42-51`), and it checks length only
  (1,024 bytes).

Export side:
- `'<' || term_text || '>'` (`vitalgraph/db/sparql_sql/bulk_export.py:435`).
- `f"<{text}>"` (`vitalgraph/endpoint/impl/data_export_impl.py:84`).

N-Triples import parses the whole file with pyoxigraph, so one bad line fails
the whole import, not one triple.

By the SPARQL grammar, these IRIs cannot be written through SPARQL UPDATE or
named as a constant in a query (not checked against the sidecar). The read side already knows the
exclusion set: `kg_query_builder.py:70-71` percent-encodes exactly these
characters when it builds a query.

## Evidence on the dev stack (2026-12-21)

Dev stack (:8001, image built from the working tree 2026-12-21 11:02 UTC), in
a scratch space created and deleted through the API:

- `POST /api/graphs/triples` with
  `{"s":"<urn:litx:a b>","p":"<urn:litx:p>","o":"\"v\""}` answers 200
  `created`. The term table holds `urn:litx:a b` as a `U` term.
- All three exporters write the IRI raw:
  - API export, `nt`: `<urn:litx:a b> <urn:litx:p> "v" .`
  - API export, `nq`: the same line with its graph.
  - `export_space_to_nquads`: the same line with its graph.
- Re-importing each file through the import API fails with
  `Parser error at line 1 between columns 1 and 15: Invalid IRI code point ' '`
  and 0 records.
- A three-line N-Triples file (a good line, the bad line, a good line) fails at
  line 2 and imports nothing. The first good line is not imported either.
- A query whose constant is `<urn:litx:a b>` is a SPARQL syntax error. The
  stored IRI can be reached only with `FILTER(STR(?s) = "urn:litx:a b")`.

## Why it matters

One bad IRI written through REST makes the whole space's export
un-reimportable. Export and re-import is the backup and migration path, and
the failure shows up only when someone needs it. The stored IRI is also
write-only data: no SPARQL query can match it by constant.

## Options

1. **Refuse at `check_uri`.** It already runs in every Python term builder
   (`sparql_sql_space_impl.py:222` and `:3770`, `emit_update.py:222`,
   `data_import_impl.py:517` and `:1553`). Add the `IRIREF` exclusion set and raise a `RequestRefused`
   subclass naming the character. Existing data is unaffected, so also:
2. **Find existing bad IRIs.** A read-only count per space of `'U'` terms
   whose text contains an excluded character, before deciding whether any
   install needs a repair step.
3. **Export defensively.** Percent-encode the excluded characters on export,
   as `kg_query_builder` does on the read side. This changes the IRI's
   identity on re-import, so it is a fallback for data already stored, not a
   substitute for 1.

## Tests

None today write an IRI with an excluded character, or export one.

- Unit: `check_uri` refuses each excluded character and accepts ordinary IRIs,
  including non-ASCII ones.
- Unit: an IRI with a space, sent through the REST quad conversion and through
  the JSONL term parse, ends in a refusal before any write.
- Vg test stack, not yet run: a REST quad with subject `<urn:litx:a b>`;
  expected today, stored. Then export the space with both exporters and
  re-import into a new space; predicted, the re-import fails on that line.
