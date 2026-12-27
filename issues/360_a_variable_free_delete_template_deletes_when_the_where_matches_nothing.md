# 360 — A variable-free DELETE template deletes when the WHERE matches nothing

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

A `DELETE { … } WHERE { … }` whose DELETE template quad has no variables runs
its delete whether or not the WHERE has any solutions.

    DELETE { GRAPH <urn:g> { <urn:e> <urn:status> <urn:active> } }
    INSERT { GRAPH <urn:g> { <urn:e> <urn:status> <urn:archived> } }
    WHERE  { GRAPH <urn:g> { <urn:e> <urn:flag> true } }

On an entity whose flag is `false`, the WHERE has zero solutions. SPARQL 1.1
Update (§3.1.3) instantiates both templates once per solution, so zero
solutions change nothing. Here the status triple is deleted and nothing is
inserted. The entity is left with no status at all.

The INSERT half is correct; only the DELETE half ignores the WHERE. So the two
halves of one request disagree.

## Evidence

`vitalgraph/db/sparql_sql/emit_update.py` (HEAD):

- `_modify_sql` (`:693`) materialises the WHERE into `_upd_bindings`
  (`:800-803`), then emits one `_delete_from_bindings` per template quad
  (`:837-842`).
- `_delete_from_bindings` (`:979`) sets `needs_bindings` only when a position
  is a variable. With none, it emits a bare delete with no reference to the
  bindings (`:1076-1080`).
- `_insert_from_bindings` always selects `FROM _upd_bindings b` (`:1103-1108`),
  so it inserts nothing on zero solutions.

Rendered offline from `_delete_from_bindings` for the template above:

    DELETE FROM sp_rdf_quad q WHERE q.subject_uuid = '16e7…'::uuid
      AND q.predicate_uuid = '16ae…'::uuid AND q.object_uuid = '4d6f…'::uuid
      AND q.context_uuid = '9787…'::uuid

Nothing in it depends on `_upd_bindings`.

`DELETE WHERE { <s> <p> <o> }` (`_delete_where_sql`, `:925`) reaches the same
code, but there the WHERE is the deleted triple itself, so the unguarded
delete is harmless.

## Why it matters

"Delete this known triple if a condition holds" is the natural way to write a
guarded change. Every such update deletes unconditionally. The loss is silent:
the request reports success.

## Options

1. Guard the bare delete on the bindings, e.g.
   `… WHERE <conditions> AND EXISTS (SELECT 1 FROM _upd_bindings)`, or
   `USING (SELECT 1 FROM _upd_bindings LIMIT 1) b`. One line.
2. Skip emitting the statement when the bindings are empty. Needs a round trip
   to know, so option 1 is simpler.

## Tests

- `tests/unit/sparql_sql/test_delete_template_binding.py:146-151`,
  `test_all_constant_template_needs_no_bindings`, asserts the defect (no
  `USING _upd_bindings`). It must change with the fix to assert the guard.
- New: an integration test that inserts `<e> :status :active` and
  `<e> :flag false`, runs the update above, and asserts the status is still
  `:active` and `:archived` was not added. Nothing at any level asserts that
  zero solutions delete nothing for a constant template.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. The update in "What", on an entity whose flag is `false`:

- The request returned `updated`. Afterwards the entity had no `status` at all:
  `:active` was deleted and `:archived` was not inserted.
- A DELETE-only form, `DELETE { <e> :flag false } WHERE { <e> :nosuch ?x }`,
  also returned `updated`, and the flag triple was gone.
- "Harmless for `DELETE WHERE`" does not hold once constants resolve
  differently on the two sides (issue 361).
  `DELETE WHERE { :s :p "a"^^<urn:t:never> }` against a stored
  `"a"^^<urn:t:type2>` has no solutions, because the WHERE matches all four term
  components. The unguarded delete still ran, resolved the literal by text, and
  deleted the `type2` triple. That happened in 5 of 5 runs.
