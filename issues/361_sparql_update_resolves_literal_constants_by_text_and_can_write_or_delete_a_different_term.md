# 361 — SPARQL UPDATE resolves literal constants by text and can write or delete a different term

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

When SPARQL UPDATE needs the `term_uuid` of a literal written in the request
(INSERT DATA, DELETE DATA, or a DELETE/INSERT template), and it has neither a
language tag nor a datatype id for it, it looks the term up by text alone:

    (SELECT term_uuid FROM {term} WHERE term_text = 'x' AND term_type = 'L' LIMIT 1)

No lang, no datatype, no `ORDER BY`. Any literal with that text can match.

Two routes reach this lookup:

- **A plain literal.** The Jena sidecar drops `xsd:string` when it serialises a
  literal, so `"x"` and `"x"^^xsd:string` both arrive with no datatype.
- **A typed literal whose datatype the space has not seen.** The datatype map
  lookup misses, so the literal degrades to the text lookup. INSERT DATA and
  INSERT templates create missing datatypes first; DELETE DATA and DELETE
  templates do not.

Results (SPARQL 1.1 requires the exact RDF term in every case):

| request | already stored | what can happen |
|---|---|---|
| `INSERT DATA { :s :p "1" }` | `"1"^^xsd:integer` elsewhere | the plain term row is written, but the quad may point at the integer term |
| `INSERT DATA { :s :p "x" }` | `"x"@en` elsewhere | the quad may point at the tagged term |
| `DELETE DATA { :s :p "a"^^<urn:t:never> }` | `:s :p "a"^^<urn:t:type2>` | may delete the `type2` triple; the spec deletes nothing |
| `DELETE WHERE { :s :p "x" }` | `"x"` stored with an explicit `xsd:string` id | the WHERE matches; the delete re-resolves by text and may pick another `"x"` term, so it deletes nothing |

Which row `LIMIT 1` returns is up to the planner, so the outcome can change
between runs.

## Evidence

`vitalgraph/db/sparql_sql/emit_update.py` (HEAD):

- `_term_uuid_subquery` (`:233-251`): computes the deterministic uuid when a
  datatype id or a lang is known, or the term is not a literal (`:243-246`).
  Otherwise the text lookup above (`:247-251`).
- Datatype lookups that can miss: `_node_to_uuid_expr` (`:329-331`),
  `_delete_data_sql` (`:614-618`), `_delete_from_bindings` (`:1045-1048`).
- Datatypes are created only for inserts: INSERT DATA (`:396-401`), modify
  insert templates (`:712-717`). DELETE DATA resolves the map only (`:405-408`).
- INSERT DATA writes the term with its real components (`:559-569`) but builds
  the quad's object with `_term_uuid_subquery` (`:581-583`). For a plain
  literal that is the text lookup.

`vitalgraph-jena-sidecar/src/main/java/ai/vital/sparqlcompiler/serializer/NodeSerializer.java:32-39`
omits the datatype when it is `xsd:string`.

The query side already does this correctly. `materialize_constants`
(`vitalgraph/db/sparql_sql/generator.py:665`) matches all four components and
treats plain and `xsd:string` as one term. The comment on `_norm_dt` (`generator.py:637-646`)
records that ingest stores strings with an explicit `xsd:string` id, while
SPARQL INSERT DATA stores them with a NULL datatype. So one RDF term already
has two `term_uuid`s, depending on which path wrote it. The WHERE of an update
and its DELETE template resolve the same constant two different ways.

Rendered offline (`_delete_data_sql`, datatype map without `urn:t:never`):

    DELETE FROM sp_rdf_quad WHERE subject_uuid = '28d7…'::uuid
      AND predicate_uuid = 'd4c9…'::uuid
      AND object_uuid = (SELECT term_uuid FROM sp_term
                         WHERE term_text = 'a' AND term_type = 'L' LIMIT 1)
      AND context_uuid = '9787…'::uuid

`_insert_data_sql` for `<urn:upd:b> <urn:upd:n> "1"` writes the term
`('1','L',NULL,NULL)`, then inserts the quad with
`(SELECT term_uuid … WHERE term_text = '1' AND term_type = 'L' LIMIT 1)`.

## Why it matters

Writes can store a term the caller never wrote. Deletes can remove a triple
the caller never named, or silently remove nothing. Both report success.
Numbers and short strings (`"1"`, `"true"`, `"yes"`) are the likeliest to
collide.

## Options

1. Resolve every update constant the way `materialize_constants` does: all four
   components, plain and `xsd:string` as one term. Drop the `LIMIT 1` text
   fallback.
2. For DELETE DATA / DELETE templates with an unseen datatype: the term cannot
   exist, so emit no delete (or compute the uuid without creating the
   datatype).
3. Normalise `xsd:string` on write in one place, so every path stores plain
   strings the same way. Existing data written both ways needs a migration or
   a lookup that accepts both.

1 and 2 fix the wrong-term writes and deletes. 3 removes the split identity
behind the last row of the table.

## Tests

No test writes, through UPDATE, a plain literal that collides with a typed or
tagged one.

- Unit: `_term_uuid_subquery` / `_insert_data_sql` / `_delete_data_sql` emit
  no `LIMIT 1` text lookup for a literal.
- Integration: `INSERT DATA { :a :n 1 }` then `INSERT DATA { :b :n "1" }`;
  `DATATYPE` of `:b :n ?o` is `xsd:string`. Repeat with `"x"@en` then `"x"`.
  Run several times in fresh spaces (the failure depends on row order).
- Integration: `INSERT DATA { :s :p "a"^^<urn:t:type2> }`, then
  `DELETE DATA { :s :p "a"^^<urn:t:never> }`; `ASK` for the `type2` triple is
  still true. Same with `DELETE WHERE`.
- Integration: a string stored by the REST path, deleted by
  `DELETE WHERE { :s :p "x" }`, is gone.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. Each case used a fresh random literal text per run.

- **DELETE DATA with an unseen datatype.** `INSERT DATA { :s :p "a"^^<type2> }`,
  then `DELETE DATA { :s :p "a"^^<never> }`. In 5 of 5 runs `ASK` for the
  `type2` triple was false. Read-only SQL showed the quad gone, the term row
  still there, and no `never` datatype row. `DELETE WHERE` gave the same
  result, 5 of 5 (see issue 360).
- **A plain literal written after a same-text typed one.**
  `INSERT DATA { :a :n 123 }`, then `{ :b :n "123" }`: `:b` was `xsd:string`
  in 10 of 10 runs. The `"x"@en`-then-`"x"` case was also correct, 10 of 10.
  These orders do not reproduce.
- **The order that does reproduce.** `{ :b :n "N" }` (the plain term is
  written), then `{ :a :n N }` (integer), then `{ :c :n "N" }`. In 5 of 5 runs
  `:c` was stored as **`xsd:integer`**. Then `DELETE DATA { :b :n "N" }`
  returned `updated` and deleted nothing.
- **Why it depends on order.** The term table's `term_text` index is a hash
  index. The `LIMIT 1` text lookup returned the most recently written term with
  that text in every run. A plain literal is resolved correctly only when no
  other term with the same text was written after the plain term was first
  created. Once one was, every later write of the plain literal points at the
  wrong term, and every DELETE of it misses.
