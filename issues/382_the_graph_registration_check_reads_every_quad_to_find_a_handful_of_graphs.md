# 382 — The graph-registration check reads every quad to find a handful of graphs

## Status: FIXED 2026-12-30 (code); verified on the scratch stack

## What

The maintenance job's graph-registration check (`issues/116`) runs once an hour per
space:

```sql
SELECT t.term_text
FROM (SELECT DISTINCT context_uuid FROM {space}_rdf_quad) c
JOIN {space}_term t ON t.term_uuid = c.context_uuid
WHERE ... NOT EXISTS (SELECT 1 FROM graph g WHERE ...)
```

`SELECT DISTINCT context_uuid` reads every quad, or every entry of
`quad_ctx_pred`, to produce a handful of values: a large space usually holds one
graph, or a few dozen. It was one of the three full-space scans seen running during
the slowest large writes (write-performance plan P1.5). It evicts the write's index
pages from shared memory, and the write then reads them from disk.
`graph_registry.register_graphs_from_data` (the repair, called by
`bulk_export.import_space`) used the same subquery.

## Fix

`graph_registry.distinct_contexts_sql` walks `quad_ctx_pred`
`(context_uuid, predicate_uuid, object_uuid)` from one context to the next (a
"loose index scan"): a recursive CTE whose steps are each
`ORDER BY context_uuid LIMIT 1`. The cost is one index descent per graph, not one
read per quad. A partitioned quad table answers each step with a Merge Append over
its partitions' indexes.

Without that index each step would be a scan. A bulk import drops a space's
secondary indexes while it loads, and a cancelled concurrent build leaves one
INVALID. `distinct_contexts_from` therefore checks that the index exists and is
valid, and otherwise keeps the plain `SELECT DISTINCT`. Both the check and
`register_graphs_from_data` use it.

## Measured

Scratch EC2 stack (r8g.2xlarge, gp3 6,000 IOPS), `vgtest_core`, the 14.4M-quad
space (one graph, `quad_ctx_pred` 1,182 MB). Cold (PostgreSQL restart and OS
page-cache drop) before each run, 2 runs each, identical:

| query | time | reads | contexts |
|---|---|---|---|
| `SELECT DISTINCT context_uuid` | 4.5 s | 205,071 | 1 |
| index walk | 4 ms | 8 | 1 |

## Tests

`tests/integration/test_graph_registration_check.py`, 13 pass on the scratch stack.
New ones:

- the walk returns exactly the plain DISTINCT's set, with no repeats, over 31 graphs
  including the default graph;
- an empty space gives nothing;
- the plan uses `quad_ctx_pred`, with no Seq Scan;
- without the index (dropped in a rolled-back transaction) it keeps the plain
  DISTINCT;
- the repair still registers every unlisted graph.

## Note

The walk depends on `quad_ctx_pred`. The same review kept that index: without it,
65 of 230 captured query shapes needed more than twice the buffers. Any future
proposal to drop it has to give this check another index that leads with the
context.
