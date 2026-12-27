# 367 — An INSERT template variable unbound in some rows fails the whole update

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

SPARQL 1.1 Update (§3.1.3) says a template triple whose variable is unbound in
a solution produces no triple for that solution. The rest of the update still
runs.

Here, the INSERT side does not filter unbound rows. A common, legal update such
as

    INSERT { ?s :q ?o }
    WHERE  { ?s :p ?x OPTIONAL { ?s :r ?o } }

should, by the code, fail with a NOT NULL violation as soon as one `?s` has no
`:r`. The whole request rolls back and the caller gets `STORE_FAILED` with
"Update operation returned false" and no reason.

The DELETE side already handles this correctly.

## Evidence

All at HEAD, `vitalgraph/db/sparql_sql/emit_update.py` unless noted.

- `_modify_sql` step 3b (`:896-911`): for each template variable, inserts term
  rows `FROM _upd_bindings b WHERE b."<col>__uuid" IS NULL`. A row where the
  OPTIONAL did not bind `?o` has both the value and `__uuid` NULL, so it is
  selected. Nothing checks that the value itself is non-NULL.
- Its `term_uuid` is `vitalgraph_term_uuid(NULL, NULL, …)`. That function
  (`sparql_sql_admin.py:67-92`) is not `STRICT`, but `convert_to(NULL)` and
  `digest(NULL)` are NULL, so it returns NULL. `NOT EXISTS (… term_uuid = NULL)`
  is true, so the row is inserted.
- The term table has `term_uuid UUID PRIMARY KEY` and `term_text TEXT NOT NULL`
  (`sparql_sql_schema.py:1053-1055`). `ON CONFLICT DO NOTHING` does not cover a
  NOT NULL violation. The statement fails.
- Step 4, `_insert_from_bindings` (`:1083-1124`), would fail the same way if
  reached: the object expression is `COALESCE(b."<col>__uuid", <uuid from
  text>)` (`_binding_uuid_col`, `:264-290`), which is NULL for an unbound row,
  and `object_uuid` is `NOT NULL` (`sparql_sql_schema.py:1090, 1118`). There is
  no `WHERE _o IS NOT NULL`.
- `execute_sparql_update` catches the exception and returns `False`
  (`sparql_sql_space_impl.py:3538-3542`). The endpoints turn that into
  `STORE_FAILED`, error "Update operation returned false"
  (`sparql_update_endpoint.py:124-129`).
- The DELETE side, `_delete_from_bindings` (`:1003-1020`), returns a no-op for
  template variables the WHERE never binds, citing §3.1.3 and the DAWG
  `delete-07` case. It does not need a per-row filter, because a `DELETE …
  USING _upd_bindings` with a NULL uuid matches nothing.

A second, related shape, also by code reading: an INSERT template variable
that the WHERE does not bind at all (a typo, or a variable used only in the
template). `_sparql_to_sql_col` returns None, step 3b falls back to the raw
name (`col = sql_col or node.name`, `:873`), and references a column
`b."<name>"` that `_upd_bindings` does not have. The update fails with an
undefined-column error. The spec says the triple is skipped.

No test covers either shape. The W3C update suite in
`tests/conformance/dawg_data` has no INSERT with an OPTIONAL-bound template
variable.

What is not confirmed offline: that the compiled WHERE leaves both the value
column and `__uuid` NULL for an OPTIONAL-unbound variable (expected for a LEFT
JOIN), and that the sidecar accepts a template variable the WHERE never binds.

## Why it matters

INSERT with OPTIONAL is the standard way to copy or derive an optional value.
Here it fails on any real data set where the optional part is sometimes
missing. It fails closed (nothing written), so it is not data damage, but it
rejects legal updates and gives the caller no reason.

## Options

1. **Filter per template triple in step 4.** Add `WHERE _s IS NOT NULL AND _p
   IS NOT NULL AND _o IS NOT NULL AND _g IS NOT NULL` to the `_ins` subquery in
   `_insert_from_bindings`. That is exactly the spec's per-solution skip.
2. **Filter step 3b.** Add `AND b."<col>" IS NOT NULL` so no term is minted
   from a NULL value.
3. **Skip never-bound variables up front**, as the DELETE side does: if a
   template triple has a variable with no SQL column, emit nothing for it.

All three are needed; each is one line.

## Tests

- Probe on the vg test stack to confirm before fixing:

      INSERT DATA { GRAPH <urn:upd:g> { <urn:upd:x1> <urn:upd:p> 1 .
                    <urn:upd:x1> <urn:upd:r> 9 . <urn:upd:x2> <urn:upd:p> 2 } }
      INSERT { GRAPH <urn:upd:g> { ?s <urn:upd:q> ?o } }
      WHERE  { GRAPH <urn:upd:g> { ?s <urn:upd:p> ?x OPTIONAL { ?s <urn:upd:r> ?o } } }

  Expected (spec): `UPDATED`, one new triple `x1 q 9`. Suspected: `STORE_FAILED`
  and "null value in column … violates not-null constraint" in the server log.
- Integration, through `execute_sparql_update`: the same, asserting exactly
  one new quad.
- Integration: `INSERT { ?s :q ?never } WHERE { ?s :p ?x }` succeeds and
  writes nothing.
- Unit: the SQL from `_insert_from_bindings` filters NULL positions.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. Both shapes fail as described:

- **The probe from the Tests section.** It returned `store_failed`, error
  "Update operation returned false". Nothing was written: `x1 q 9` was absent.
  Server log: `null value in column "term_uuid" of relation "…_term" violates
  not-null constraint`. The failure is the term upsert in step 3b. The column it
  fails on is `term_uuid` (NULL from `vitalgraph_term_uuid(NULL, …)`), not
  `term_text`. Same fix.
- **`INSERT { ?s :q ?never } WHERE { ?s :p ?x }`.** It returned `store_failed`.
  Server log: `column b.never does not exist`.
