# 366 — SPARQL changes do not move the modification stamp that if_unmodified_since checks

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; reproduced on the dev stack 2026-12-21)

## What

The REST KG write paths use `hasObjectModificationDateTime` as an
optimistic-concurrency token (`issues/253`). A client reads it, and sends it
back as `if_unmodified_since`. The write is refused (`StaleWrite`) if the stored
value has changed.

A SPARQL update never moves that value. So after a SPARQL edit to an entity, its
frames or its slots, a REST writer holding the old token passes the check and
overwrites the SPARQL change. That is the lost update the token exists to
prevent.

More generally, SPARQL UPDATE neither stamps nor protects the four
server-managed properties (`hasObjectCreationTime`,
`hasObjectModificationDateTime`, status, entity type). An update can set them
to any value, delete them, or change the entity without touching them.

## Evidence

All at HEAD.

- `vitalgraph/kg_impl/kg_backend_utils.py:231-270`, `_compare_stamp`: reads the
  subject's `MODIFICATION_TIME_URI` quad and raises `StaleWrite` if its text
  differs from `if_unmodified_since`. Called from the entity delete
  (`sparql_sql_space_impl.py:2248-2250`) and the frame and subject write paths
  (`delete_frame_slots`, `update_subjects_graph`, `delete_frame_subtrees`;
  `kg_backend_utils.py:1423, 2385, 2753`).
- `vitalgraph/kg_impl/kg_server_properties.py:26-30`: "a caller sends
  `hasObjectModificationDateTime` back as `if_unmodified_since`".
- REST writes stamp through `stamp_entity_server_properties`
  (`kg_server_properties.py:65`) and `_stamp_subject`
  (`kg_backend_utils.py:273`).
- `execute_sparql_update` (`sparql_sql_space_impl.py:3201-3542`) has no
  stamping step and no check on these predicates.
- The only follow-up is `nudge_backfill`, called after a successful
  `/sparql/update` (`sparql_update_endpoint.py:115-116`) and `/sparql/insert`
  (`sparql_insert_endpoint.py:143-144`). Not after `/sparql/delete`, and not
  for `/api/graphs/graph` COPY/MOVE/ADD.
- The backfill fills only **missing** properties. Its finder selects entities
  where any of the four is `NOT EXISTS` (`kg_server_properties.py:378-409`,
  `_backfill_one_batch_sql` at `:479`). An entity that already has a stamp keeps
  the old one after a SPARQL change.

## Why it matters

`if_unmodified_since` is how clients avoid lost updates on concurrent edits.
SPARQL is a supported write path, and the server itself uses it internally.
Any SPARQL change to an entity's graph is invisible to the guard, so the guard
gives false assurance: the REST write succeeds and silently discards the
SPARQL change.

A SPARQL update can also write a second `hasObjectModificationDateTime` value.
`_compare_stamp` then raises `AmbiguousStamp` and every guarded write to that
entity is refused until the duplicate is repaired.

## Options

1. **Touch the stamp of every entity the update changes**, in the update's
   transaction. The groupings are already resolved for locking: for WHERE-bound
   ops by `acquire_update_locks`, and for data ops once `issues/364` is fixed.
   Replace each grouping's `hasObjectModificationDateTime` with `now()`, as
   `_stamp_subject` does. Skip it when the update itself sets the stamp, or
   (better) reject that, see 2.
2. **Protect the server-managed predicates.** Refuse an update whose templates
   or data blocks write or delete any of the four predicates for a non-admin
   caller. The server's own internal callers (`touch_entity_modification_time`)
   would need an internal flag.
3. **Document it.** State that SPARQL writes bypass the concurrency token and
   that callers mixing SPARQL and guarded REST writes must not rely on it. This
   is the minimum if 1 is deferred.

1 fixes the lost update. 2 closes the rest. Both depend on knowing which
entities an update touched, which `issues/364` also needs.

## Tests

- Integration, vg test stack: create a KGEntity via REST; read the stamp T0.
  Change its name with a SPARQL `DELETE/INSERT … WHERE`. Read again: expect
  T1 ≠ T0. Fails on HEAD.
- Then a REST entity frame update with `if_unmodified_since=T0`: expect a
  conflict, and the SPARQL change preserved. Fails on HEAD.
- The same with `INSERT DATA` / `DELETE DATA` on one slot of the entity.
- If option 2 is taken: a non-admin `INSERT DATA` of
  `hasObjectModificationDateTime` is refused.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, :8001, image built from the working tree at
11:02 UTC), a scratch space created and deleted through the API, a fresh
uuid4 hex in every URI. The probe followed the Tests section:

1. Created a KGEntity and one frame through REST. Read the stamp:
   T0 = `2026-12-21T12:15:32.426508+00:00`.
2. Ran a SPARQL `DELETE/INSERT … WHERE` changing `hasName` to "changed". It
   returned `updated`.
3. Read again. The name was "changed" and the stamp was still T0.
4. Sent `create_entity_frames(…, if_unmodified_since=T0)`. It was accepted:
   success, `is_conflict=False`.
