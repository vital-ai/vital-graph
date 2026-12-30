# 380 — The slot-sort shortfall breakdown probes every slot one at a time; the fuzzy populator takes the subject-only index

## Status: OPEN 2026-12-30. The shortfall breakdown is rewritten set-based (option 2); the populator (option 3) is not yet done

Option 2 is in `entity_slot_sort_gap`. Verified as follows:

- Integration test `test_the_set_based_counts_match_the_per_slot_probe` checks it
  against the old per-slot query. Its fixture has a slot typed in two graphs,
  several values on one slot, and a value plus an entity value on one slot.
- The 75 slot-sort and maintenance integration tests pass on the scratch stack.
- On the 14.4M-quad space the shipped function returns the same counts as the
  old query, in 1.18 s.

## What

Two queries read `idx_quad_subj (subject_uuid)` where another path is much
faster from a cold cache:

- `sync_entity_slot_sort.py` (`WITH slots AS ...`, the shortfall breakdown run
  by maintenance): for every slot-type quad, two correlated
  `EXISTS (... v.subject_uuid = q.subject_uuid AND v.predicate_uuid ...)`
  probes. On a 14.4M-quad space that is 858k slots, so about 1.7M random index
  probes.
- `vectorization/fuzzy_populator.py` (subject collection for a fuzzy scope):
  `q.subject_uuid IN (...)` with `pred_t.term_text = ANY(...)`. It also reads
  `object_uuid`, so `quad_subj` serves it only with a heap fetch per row.

The first version of this issue blamed the heap fetches for both queries. For the
shortfall breakdown that is wrong: a rewrite that is index-only throughout (the
pkey, equality on subject and predicate) is just as slow cold (84.8 s against
83.4 s). The cost is the per-slot random probing itself, into any structure too
large to stay cached.

## Measured

Scratch EC2 stack (r8g.2xlarge, gp3 6,000 IOPS), `uw_prodshape2` (14.4M quads),
2026-12-29/30. `EXPLAIN (ANALYZE, BUFFERS)`, alternative indexes dropped in a
rolled-back transaction. "Cold" means a PostgreSQL restart plus an OS page-cache
drop before each run. Two cold runs per cell, within 1% of each other.

Index sizes on that space:

| index | size |
|---|---|
| `quad_subj (subject_uuid)`, today | 165 MB |
| `(subject_uuid) INCLUDE (predicate_uuid)` | 680 MB |
| `(subject_uuid, predicate_uuid)` | 680 MB |
| `quad_ps (predicate_uuid, subject_uuid)` | 680 MB |
| pkey | 1,537 MB |

Both candidates are about 4x today's index. B-tree deduplication is off for an
index with INCLUDE columns, and most (subject, predicate) pairs are distinct, so
neither keeps the small index's advantage.

Cold, the three queries that depend on the choice:

| query | today | covering INCLUDE | (s, p) key | `quad_subj` dropped | set-based rewrite, today's index |
|---|---|---|---|---|---|
| shortfall breakdown | 83.4 s (229k reads) | 4.6 s (93k) | 5.1 s (93k) | 11.8 s | **1.7 s (11k)** |
| edge dangling-endpoint probe (`issues/356`) | **3.8 s (37k)** | 6.4 s (103k) | 6.4 s (103k) | 30.7 s | n/a |
| fuzzy populator | 4.8 s (8.1k) | 2.9 s * | 2.9 s * | 2.9 s | not tried |

\* The populator does not use either candidate. It falls back to the pkey
(index-only, since it needs `object_uuid`), exactly as it does when `quad_subj`
is dropped.

Warm replay of all 86 captured read shapes under each index (min of 3): no other
shape moved by more than 20%. The shortfall breakdown went from 3.9 s to 3.1 s
with INCLUDE and to 4.2 s with the (s, p) key, and from 3.8 s to 1.1 s with the
set-based rewrite. The dangling probe went from 1.9 s to 2.2 s under either
candidate.

## Why not drop `idx_quad_subj`

The same review checked every query shape that uses it (auto_explain over the
integration suite, the perf benches, the API tests and two full maintenance
cycles: 5,103 plans, 115 shapes). For subject-ONLY existence probes it is the
right index, and the cheap one to keep cached. Without it, the edge
dangling-endpoint probe takes 30.7 s cold instead of 3.7 s.

## Options

1. **Covering or two-column `quad_subj`.** Measured above, and rejected. It fixes
   the shortfall breakdown (83 s to 4.6 s), but:
   - the dangling probe gets 1.7x slower cold;
   - the index is 4x larger, and it is maintained on every quad write and
     probed by the write prefetch;
   - it does nothing for the populator, which needs `object_uuid`.
2. **Rewrite the shortfall breakdown set-based (recommended).** Each side is one
   index-only range read of `quad_ps` in subject order, and the sides are then
   joined. It returns the same counts and needs no new index or migration:

   ```sql
   WITH s  AS (SELECT subject_uuid FROM quad WHERE predicate_uuid = $1),
        hv AS (SELECT DISTINCT subject_uuid FROM quad WHERE predicate_uuid = ANY($2)),
        he AS (SELECT DISTINCT subject_uuid FROM quad WHERE predicate_uuid = $3),
        slots AS (SELECT s.subject_uuid, hv.subject_uuid IS NOT NULL AS has_value,
                         he.subject_uuid IS NOT NULL AS has_entity
                    FROM s LEFT JOIN hv ON hv.subject_uuid = s.subject_uuid
                           LEFT JOIN he ON he.subject_uuid = s.subject_uuid)
   SELECT ... FROM slots
   ```

   Cold 83.4 s to 1.7 s, warm 3.8 s to 1.1 s.
3. **The populator.** Its cold cost is 4.8 s against 2.9 s on the pkey, and it is
   a background job. A rewrite that resolves the predicate UUIDs first and
   probes `subject_uuid = ANY(...) AND predicate_uuid = ANY(...)` would match
   the pkey prefix. Not tried yet, and lower priority.
4. **Planner costs** (`random_page_cost`, `effective_cache_size`): too global
   to change for this, and the right values depend on each install.

## Not measured

- The 100k lead space (its snapshot is not in the scratch bucket).
- The set-based rewrite on a space whose value predicates cover far more
  subjects than the slot type does (`hv` would then be the large side). The
  read is still one sequential range of `quad_ps`.
- Write cost of the candidate indexes. Not needed once option 1 is rejected on
  the read side.
