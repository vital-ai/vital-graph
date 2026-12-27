# 375 — N-Triples import finds a bad term only after it has truncated or cleared the target

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading). Reproduced on the dev stack 2026-12-21: incremental replace (job API and CLI) and bulk `force` both lose the existing data on a bad term.

## What

Both N-Triples / N-Quads importers do their destructive step first and parse
the file second. Any failure while parsing therefore leaves the target worse
than before the import:

- **Bulk with `force`** (`import_ntriples_bulk`): the space's quad, term and
  edge tables are truncated and committed, then the file is parsed. A failure
  leaves an **empty space**.
- **Incremental with `replace`** (`import_ntriples_incremental`): the graph's
  quads and edges are deleted and committed, then the file is parsed and
  written in batches that each commit on their own. A failure at line N
  leaves the graph holding **only the batches before N**.

This applies to any parse-time failure, for example:
- a syntax error pyoxigraph reports;
- an RDF 1.2 triple term (`AttributeError`, `issues/370`);
- an IRI over 1,024 bytes (`UriTooLong` from `check_uri`);
- before `8f72a5e7`, any blank node (`issues/359`).

## Evidence

Code order in `vitalgraph/endpoint/impl/data_import_impl.py` at HEAD.

Bulk (`import_ntriples_bulk`, `:584`):
1. `:622-633`: with `force`, `TRUNCATE` the quad table, the term table
   (`CASCADE`) and the edge table, in a transaction that commits.
2. `:639-646`: drop the non-PK indexes.
3. `:667`: `_scan_datatype_uris(file_path)`, the first full pyoxigraph parse.
4. `:672`: pass 1, `_parse_ntriples_terms`, which classifies every term
   (`:527`, `:530`) and calls `check_uri` (`:517`).
5. `:770-779`: the `finally` recreates the indexes (`issues/156`), so the
   space ends empty but indexed.

Incremental (`import_ntriples_incremental`, `:835`):
1. `:878-891`: with `mode == "replace"`, `DELETE` the graph's quads and edge
   rows, in a transaction that commits.
2. `:923`: `_scan_datatype_uris`, the first parse.
3. `:930-992`: parse and classify (`:932`, `:944`); every `batch_size` quads,
   `_flush_incremental_batch` commits a batch (`:1533`), which also calls
   `check_uri` (`:1553`).

Reach:
- Incremental `replace` is reachable from the CLI (`vitalgraphimport ...
  --replace-mode replace`) and from the import job API (`mode` on the job,
  `vitalgraph/jobs/import_export_manager.py:415`, `:439`). The job is marked
  `failed` with `str(e)` (`import_export_manager.py:386-390`).
- Bulk `force` is not exposed by `vitalgraph_import_cmd.py` (its bulk call,
  `:176`, passes no `force`). It is reached through
  `scripts/perf_seed_data.py:462` and direct callers of `ImportEngine`.

The JSONL quads (`:1094-1107`) and vital-block (`:1349-1362`) incremental
imports clear the graph first in the same way. A line that is not JSON is
skipped there rather than raised, but a `UriTooLong` in a later batch would
leave the same partial graph. Not checked further.

## Why it matters

A bad input file should fail with the target unchanged. Today a typo, a
foreign construct or one over-long IRI in a replace import destroys the graph
it was meant to replace, and the bulk `force` load empties the whole space.
The job status says `failed`, but not that data was removed.

## Options

1. **Validate before destroying.** Run a full parse-and-classify pass (the
   same `_classify_node` and `check_uri` the write uses) before the truncate
   or delete. Bulk already parses the file twice (`_scan_datatype_uris`, then
   pass 1) and holds every term in memory after pass 1, so moving the
   truncate and index drop to after pass 1 costs nothing extra: pass 1 does
   not touch the database except to resolve datatypes. Incremental needs one
   extra read of the file.
2. **Replace in one transaction.** For incremental `replace`, delete and load
   in a single transaction, or load into a staging graph and swap. That
   protects against every failure, not only parse failures, but holds a long
   transaction and does not fit the checkpoint/resume model.
3. **At least say what happened.** The failure message states that the graph
   was cleared (or the space truncated) and how many quads were committed
   before the failure.

1 is the smallest change for bulk. For incremental, 1 covers parse failures;
2 is the full fix.

## Tests

- `tests/integration/test_interrupted_bulk_import_keeps_indexes.py`
  (`test_a_failed_bulk_import_restores_every_index`) already simulates a
  pass-1 failure with `force=True`. It asserts only that the indexes come
  back. Extend it: the space's quads before the failed import are still there.
- New: an incremental `replace` import of a file whose last line is invalid,
  into a graph that already holds data. The graph keeps its old contents.
- Vg test stack, not yet run: a two-line file, a good triple then a triple
  term, imported with `--mode incremental --batch-size 1`, then again with
  `--replace-mode replace` over a graph that already holds data. Record the
  exit code, the message and the graph's quad count.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, `:8001`), image built 2026-12-21 11:02 UTC from
the working tree, including another session's uncommitted changes. One scratch
space, deleted afterwards. The file was a good triple followed by an RDF 1.2
triple term:

    <urn:s1> <urn:p> <urn:o1> .
    <urn:s2> <urn:p> <<( <urn:a> <urn:b> <urn:c> )>> .

| path | before | result | after |
|---|---|---|---|
| import job API, `mode: append`, `config.batch_size: 1` | empty graph | `failed`, `'pyoxigraph.Triple' object has no attribute 'value'` | 1 quad (`urn:s1`) |
| import job API, **`mode: replace`**, `batch_size 1` | graph with 3 quads | `failed`, same message | **1 quad** (`urn:s1`); the 3 originals are gone |
| CLI `--mode incremental --batch-size 1` | empty graph | exit 1, `AttributeError: …` | 1 quad |
| CLI `--replace-mode replace --batch-size 1` | graph with 2 quads | exit 1 | **1 quad** |
| `import_ntriples_bulk(force=True)` | space with 60,039 quads, 95,555 terms, 18 graphs | exit 1, `AttributeError: …` | **0 quads, 0 terms, 0 graphs**; 12 of 12 indexes restored |

The CLI runs went through a wrapper that registers the space's storage key
before calling the unmodified `main()`; the CLI on its own cannot resolve a
keyed space. Bulk `force` was called on `ImportEngine` in the app container.

Neither the job record nor the CLI output says the graph was cleared or how
many quads were committed. The job's `error_message` names neither the
construct nor the line.

Same shape through a non-parse failure: on the overloaded host, two large
import jobs (`mode: append`) died with a bare `TimeoutError` from `asyncpg
executemany` in `_flush_incremental_batch`. They recorded `error_message: ""`
and left 55,000 of 300,000 and 5,000 of 120,002 quads committed.
