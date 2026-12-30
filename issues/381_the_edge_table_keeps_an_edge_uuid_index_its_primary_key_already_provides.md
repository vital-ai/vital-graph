# 381 — The edge table keeps an (edge_uuid) index its primary key already provides

## Status: FIXED 2026-12-30 (schema + migration); each install runs the migration before deploy

## What

Every space's edge table has

- `PRIMARY KEY (edge_uuid, context_uuid)`, and
- `idx_{space}_edge_edge ON edge (edge_uuid)`.

The second is the first one's leading column. Every query that filters, joins or
orders on `edge_uuid` can use the primary key with the same index condition. The
extra index costs one more random index write per edge, and one more index for
the write prefetch to probe (2.3% of its reads on a decision-sized write,
scratch, cold).

## Why it was there

It came from the edge materialized view, which had three indexes:

- `(source_node_uuid, dest_node_uuid)`, forward traversal;
- `(dest_node_uuid, source_node_uuid)`, reverse traversal;
- `(edge_uuid)`, "edge entity lookup: when other triples reference the edge".

A materialized view cannot have a primary key, so `(edge_uuid)` was the only way
to find an edge by its uuid. When the view became a maintained table, the table
got `PRIMARY KEY (edge_uuid, context_uuid)`, and the three view indexes were
copied across unchanged. Nothing recorded that the new key already led with
`edge_uuid`. Issues 238 and 253 later named `idx_edge_edge` as the index their
`edge_uuid = ANY(...)` lookups used. That is the index the planner picked, not
one those lookups need.

## Query shapes

Every statement that reads `edge_uuid`:

| shape | where | served by the pkey |
|---|---|---|
| `edge_uuid = ANY($1)` | `sync_entity_slot_sort.py`, `sync_edge_table.py` | leading column |
| `dest_node_uuid = ANY OR edge_uuid = ANY` (BitmapOr) | `sync_frame_slot_table._edge_source_nodes` | the `edge_uuid` arm |
| `edge_uuid = ANY AND context_uuid = $2` | `sync_edge_table.py` delete | both columns |
| generated joins `e.edge_uuid = q.subject_uuid` | traversal, fan-out, type agreement | probe or merge join in `edge_uuid` order |
| keyset walks on `(edge_uuid, context_uuid)` | `sync_edge_table.py` | already the pkey |

A partitioned edge table is split by `context_uuid`, so a lookup by `edge_uuid`
alone visits every partition with either index.

## Measured

Scratch EC2 stack (r8g.2xlarge, gp3 6,000 IOPS), `vgtest_core`, 2026-12-30. The
14.4M-quad space has 1.02M edges:

| relation | size |
|---|---|
| `idx_edge_edge` | 30.8 MB |
| `edge_pkey` | 48.4 MB |
| edge heap | 106.6 MB |

**Every captured shape.** auto_explain logged every plan (no analyze) on today's
schema. It covered the integration suite (1,097 tests), the query-tier perf
benches and two full maintenance cycles: 1,045,676 plans. 28 shape groups used
`idx_edge_edge`. Each was replayed `EXPLAIN (ANALYZE, BUFFERS)` 3x with the
index and 3x with it dropped in a rolled-back transaction:

- 21 replayed. Every one moved to `edge_pkey` with the same index condition and
  the same buffer count, and no shape gained a sequential scan. The slowest were
  generated SPARQL statements at 1.6 s and 3.6 s warm: 1,346,488 and 15,801,258
  buffers, identical in both arms.
- 2 ran on a test space since dropped. They are the same
  `edge_uuid = ANY($1)` form as replayed shapes.
- 2 were the tests' own `EXPLAIN` statements (utility statements, not replayable),
  and 1 no longer chose the index when replayed.

**Cold, 3 runs per arm** (PostgreSQL restart and OS page-cache drop before each):

| statement | with `idx_edge_edge` | without |
|---|---|---|
| write-path lookup `dest_node_uuid = ANY OR edge_uuid = ANY`, 2,000 uuids | 62-64 ms, 101 reads | 64-66 ms, 108 reads |
| edge fan-out refresh (forward) | 2.11-2.14 s | 2.10-2.15 s |
| query-path edge type agreement | 87-90 s | 89-90 s |

The fan-out and type-agreement plans do not use either index: both scan the
edge table sequentially, in both arms.

**Cold writes, 3 pairs.** One decision-sized write: 1,644 terms, 8,165 quads,
581 edges.

| | with | without |
|---|---|---|
| total | 6.55 / 6.61 / 6.50 s | 6.48 / 6.40 / 6.57 s |
| `edge_sync` | 0.076 / 0.069 / 0.060 s | 0.063 / 0.060 / 0.047 s |
| WAL total | 123.3 / 122.6 / 123.4 MB | 119.9 / 119.9 / 120.5 MB |

The steady signal is about 3 MB less WAL per write (about 2.7%). The time saving
is within run-to-run noise at this size; it grows with the edge count of a write,
since every new edge saved one random leaf write.

**The migration**, run on that database: the dry run listed 26 indexes, each
covered by its space's valid pkey. `--apply` dropped all 26, and a second
`--apply` found nothing to do.

**Tests on the new schema**, with every space created without the index:

- Integration: 1,095 passed, 2 failed. One is
  `test_write_prefetch.py::test_the_probes_cover_the_edge_tables_key_indexes`,
  which asserted an `(edge_uuid)` probe; it now asserts the pkey probe, and
  passes. The other, `test_index_sync_queue.py::test_a_burst_is_bounded_and_does_not_starve_the_pool`,
  fails the same way on today's schema on this instance.
- Unit: 6,809 passed.

## Fix

- `sparql_sql_schema.py` no longer creates `idx_{space}_edge_edge`.
- `scripts/migrate_drop_redundant_quad_indexes.py` (the existing redundant-index
  migration) now lists it, covered by `{space}_edge_pkey`. As before: dry run by
  default, drops only where the covering index is valid, waits instead of timing
  out, `DROP INDEX CONCURRENTLY` except on a partitioned table, where a plain
  `DROP INDEX` takes a short ACCESS EXCLUSIVE lock on the parent. Idempotent;
  run per install as a pre-deploy step.
- Unit tests: `tests/unit/test_edge_edge_index_is_redundant.py`.
