# 383 — The trigram index covers every URI to serve searches of literal text

## Status: FIXED 2026-12-30 (code + migration, uncommitted); each install runs `scripts/migrate_trgm_literal_only.py`

## What

Every space's term table has one GIN trigram index,
`idx_{space}_term_trgm ON term USING gin (term_text gin_trgm_ops)`. It covers
every term's text. On a large space almost all of that text is URIs. A 1% sample of
a 13.9M-term table:

| term kind | share of terms | share of text bytes |
|---|---|---|
| URIs | 95.0% | 98.0% |
| string literals | 2.1% | 1.6% |
| numbers, dates | ~3% | 0.4% |

Text search targets literal values. A plain `CONTAINS` / `STRSTARTS` / `STRENDS` /
`REGEX` on a variable matches literals only: a URI is a type error under
§17.4.3, and the push-down already emits `term_type = 'L' AND (...)`. So the index
was about 50x the text it serves, and every new URI term paid a trigram write. A
decision-sized write adds ~2,000 new terms, nearly all of them URIs.

## Decision

Text search over URI text is not indexed. Only `STR(?x)` makes a text function see
a URI's text, and such searches now run as follows:

- **Not pushed down.** They are evaluated above the join, over the rows the rest of
  the query produced. URI matches are found exactly as before.
- **Refused when nothing else bounds the pattern** and the term table is large
  (`UnindexableTextSearch`, the existing guard for unindexable needles). The message
  names `STR()` and says what to do instead.

## Change

- **Schema:** `idx_{space}_term_trgm ... WHERE term_type = 'L'`
  (`trgm_pending.INDEX_PREDICATE`, `index_definition_sql`). Same name, same
  pending-list limit.
- **`text_needle.is_servable(..., stringified)`:** a STR() text search is never
  servable. All five callers pass the flag, so the push-down, its gate and the
  selectivity count agree.
- **`semijoin` text counts:** they carry `term_type = 'L' AND (...)` exactly as the
  push-down does. Without it the count could not use the partial index and would
  read every term.
- **Class-translating REGEX** (`\p{L}`, `\i`, `\c`): matched
  `COLLATE "und-x-icu"`, which no index on `term_text` serves. Before this change
  such a pattern was pushed down as a full term scan whenever it had a 3-character
  literal run. It is now pushed only with a required literal
  (`collated_regex_prefilter`), ANDed in front as a `LIKE` the index serves.
  Without one it is not pushed. The extractor is strict, since a wrong literal
  would drop rows: no alternation, no runs inside groups, not with flag `x`, and
  only an ASCII literal when case-insensitive.
- **Existing spaces:** `scripts/migrate_trgm_literal_only.py`, an idempotent
  per-install step. It builds the partial index concurrently under a staging name,
  drops the old one concurrently, then renames. It finishes an interrupted run.
- **Maintenance** warns once per space whose index still covers URIs.

## Not affected

- `vg:trigramSimilarity`, the `vg_resolve` fuzzy fallback and the search CLI call
  `similarity()` / `word_similarity()` functions. A trigram index serves only the
  `%` operators, so they never used it.
- The triples endpoint's `LOWER(term_text) LIKE` never used it either.
- `idx_term_tt` (exact term lookup) and the FTS tables are separate and unchanged.

## Measured

Scratch EC2 stack (r8g.2xlarge, gp3 6,000 IOPS), `vgtest_core`, 2026-12-30.

**Size.** On the 14.4M-quad space, 15,513 of 2,072,169 terms are literals
(0.75%). Its index went from 296 MB to 2.4 MB, and the 26 spaces from about
1.13 GB to 108 MB together. A literal-heavy space keeps its size (30 MB both
ways).

**Every query shape that used the index.** auto_explain over the integration
suite, the perf benches and two maintenance cycles, on the committed code: 15
shape groups. Each was replayed with the full index only, then with the
literal-only index only (warm, min of 3):

| shape | full → literal-only | |
|---|---|---|
| analytics type counts, quad form (`'%Slot%'`, `'%Frame%'`) | 628 → 1,143 ms, 107 → 751 ms | rewritten, below |
| analytics type counts, `rdf_stats` form | 107 → 0.1 ms | faster |
| generator text count, old form without `term_type = 'L'` | lost the index | fixed in `semijoin` |
| generator text searches with `term_type = 'L'` | same plans, now on the small index | |
| test-harness probes of URI text (fixture checks, a test's setup) | lost the index | test code only |

**The analytics rewrite.** The quad-form type counts joined the quads to every
term whose text matched (`LIKE '%Slot%'`, which also matches instance URIs).
`_type_counts_sql` now lists the distinct vitaltype objects with a loose index
scan on `quad_po` (one descent per type), applies the pattern to that short
list, and counts the matching types. Same rows:
`test_analytics_type_counts_walk_types` compares it with the old SQL for all four
patterns, whole space and per graph.

**Cold literal searches** (`term_type = 'L' AND term_text LIKE '%x%'`, PostgreSQL
restart and page-cache drop before each):

| needle | full index | literal-only |
|---|---|---|
| `approved` | 42 ms, 270 reads | 8 ms, 22 reads |
| `smith` | 5 ms, 9 reads | 2 ms, 4 reads |
| `decision` | 2,201 ms, 9,113 reads | 2,196 ms, 9,113 reads |

`decision` matches many literals in this dataset, and the planner reads every
literal row through `idx_term_type` in both arms. It is unchanged by this work.

**Writes**, one decision-sized write (1,644 terms, 8,165 quads), cold, 3 runs per
arm: WAL 122.9 / 123.4 / 123.0 MB → 121.0 / 120.0 / 121.0 MB, `tq_insert`
0.89-0.96 s → 0.91-0.95 s. The trigram merge was already off the write path
(the pending-list limit, P1.2 T1). What this saves is the index's size, its
cache footprint and the maintenance merge.

**The migration**, on that database: the dry run listed 26. `--apply` built the
14.4M space's index from scratch in 1.4 s, and finished the 25 others from
staged indexes. A re-run found nothing to do, and no full trigram index was left.

**Tests on the new code:** integration 1,106 of 1,107. The one failure,
`test_index_sync_queue.py::test_a_burst_is_bounded_and_does_not_starve_the_pool`,
fails the same way on the committed code on this instance. The trigram,
analytics, text-filter and graph-registration files pass 24/24. Unit: 6,838
passed.

## Tests

- Unit:
  - `test_needed_texts` (literal-only conditions, STR not measured);
  - `test_unindexable_text_search` (STR not servable; the refusal message; the
    collated-regex prefilter cases);
  - `test_trgm_pending_list` (literal-only DDL, the maintenance warning,
    reading the predicate back).
- Integration:
  - `test_search_trigram_index`: the index is partial; a search without the
    literal predicate cannot use it; end-to-end CONTAINS pushed vs STR found above
    the join; a `\p{L}` regex keeps its answer, including a non-ASCII letter, and
    the index.
  - `test_text_filter_emptiness_is_measured_right`: STR(?s) subject searches still
    find their subjects.
