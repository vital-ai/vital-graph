# 378 — Space rename and re-key refuse every space that has the mapping-key unique indexes

## Status: FIXED 2026-12-27, unit-tested; the rename, re-key and storage-key migration integration tests pass on the rebuilt vg test stack

## What

`4f92d74c` (released in v0.0.51) gave every new space two unique indexes,
`uq_{space}_search_mapping_key` and `uq_{space}_fuzzy_mapping_key`
(`sparql_sql_schema.mapping_key_index_sql`).
`scripts/migrate_mapping_key_unique.py` adds them to existing spaces.

A space rename maps each object name from the old id to the new one by
matching `{decorator}{old}` as a leading token (`space_rename._map_name`).
The known decorators were `idx_`, `trg_`, `ck_` and none. `uq_` was not
among them, so both indexes were unmappable. A name that can't be mapped is a
hard refusal, by design, because skipping it would orphan the object under the
old id. So every space carrying the indexes refused to rename:

    SpaceRenameRefused: 2 object name(s) could not be mapped from 'inttest_rk8'
    to …, and skipping one would orphan it under the old id:
    uq_inttest_rk8_fuzzy_mapping_key, uq_inttest_rk8_search_mapping_key

The re-key (`space_rekey`) uses the same decorator list, so it refused too, and
with it the storage-key migration (`scripts/migrate_space_storage_key.py`).

Nothing was changed when it refused: the space stayed as it was, under its old
id. The cost is that an install couldn't rename or re-key any space created
since v0.0.51, or any space the mapping-key migration had run on.

## Evidence

The full integration suite on the vg test stack (2026-12-26 and 2026-12-27):
21 failures, all `SpaceRenameRefused` naming those two indexes.

- `tests/integration/test_space_rename.py`: 12
- `tests/integration/test_space_rekey.py`: 8
- `tests/integration/test_migrate_space_storage_key.py`: 1

Some of them then failed with "no space … registered", following on from the
refusal.

## Fix

`uq_` added to `space_rename._DECORATORS`. The re-key imports the same tuple,
so one change fixes both.

So that a new naming pattern can't slip past again, a unit test now reads
every name the schema's own DDL creates for a space and requires each to map:

- tables, plain and partitioned;
- indexes, constraints, triggers and functions;
- a vector and an FTS data table and the FTS trigger.

It fails without the fix, naming exactly these two indexes, and no other name.

## Tests

- `tests/unit/test_space_rename_name_mapping.py::TestEveryNameTheSchemaCreatesMaps`.
- `tests/integration/test_space_rename.py`, `test_space_rekey.py` and
  `test_migrate_space_storage_key.py`, all passing on the rebuilt vg test
  stack.
