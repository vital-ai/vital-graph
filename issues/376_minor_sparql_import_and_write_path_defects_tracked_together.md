# 376 — Minor SPARQL, import and write-path defects, tracked together

## Status: OPEN 2026-12-21 — a tracking list; 13 of 24 items fixed and 1 half fixed 2026-12-21, unit-tested, verified on the dev stack 2026-12-21 and on the rebuilt vg test stack 2026-12-27 (all 13 end-to-end checks pass)

**Fixed 2026-12-21.** Items 7, 8, 9, 10, 13, 15, 16, 17, 18, 19, 21, 22 and 23,
and the Python half of 12. Also fixed, found while doing 17: an uploaded import
file's name was joined into the staging path as given, so a filename containing
`../` could write outside the staging directory. It is now reduced to its base
name. What changed:

- `vitalgraph/utils/text_guard.py` (new): `bad_text_reason` / `check_text`
  refuse U+0000 and lone surrogates. Called by:
  - `POST /triples`: `INVALID_REQUEST`, naming the quad and field, not HTTP 500;
  - SPARQL query: an error response instead of a wire-protocol failure;
  - the three SPARQL update endpoints;
  - the import term classifiers (`_classify_node`, `_parse_nquads_term_typed`,
    now wrappers around the `_unchecked` originals), so N-Triples, N-Quads,
    JSONL and vital-block imports name the term instead of failing with
    PostgreSQL's raw encoding error.
- `SparqlSQLSpaceImpl.execute_sparql_update_detailed` returns `(ok, reason)`;
  `execute_sparql_update` wraps it unchanged for its other callers. The
  update, insert and delete endpoints report the reason through
  `endpoint/sparql_update_result.run_sparql_update` instead of "Update
  operation returned false". A reason is never empty: a bare exception is
  named by its type.
- Empty messages: `POST /triples` and the import job name the exception type
  when it has no text.
- `jena_sidecar_client._raise_for_status` keeps the sidecar's error code and
  message.
- `map_update_op` raises on an unknown update type.
- The import CLI loads the space's storage key before importing.
- The import job reads `quads_inserted`, so `records_done` is the real count.
- Deleting an import job removes its staged file (only inside the staging
  directory).
- Post-commit edge-sync, cache-invalidation and segmentation failures after a
  SPARQL update log at WARNING.
- The query endpoint no longer logs result bodies, and its per-query lines are
  DEBUG.
- The graph-registration watch skips `urn:default`.
- `vitalgraph/transfer/` (`HTTPFetcher`, no importers) is deleted.
- `docs/OVERVIEW.md` states simple entailment only, the `rdfs:subClassOf*`
  workaround, and that `SERVICE` and remote `LOAD` are not supported.

**Verified on the dev stack 2026-12-21** (image rebuilt from the working tree;
`test_scripts/debug/_verify_376_dev.py`, scratch space created and deleted
through the API). Every check passed:
- `POST /triples` with a NUL or a lone surrogate gives HTTP 200
  `invalid_request`, naming the quad and field.
- A SPARQL query or update containing NUL is refused with the reason.
- A `SERVICE` update reports `UnsupportedSparqlElement: … ElementService …`.
- An update over 1 MB reports `SPARQL input exceeds 1000000 byte limit`.
- A good update still succeeds.
- A 5-quad job import records `records_done: 5`.
- A NUL literal in an import fails the job with
  `Import term contains a NUL character … a\x00b`.
- An upload named `../../evil376.nt` is staged as `<job>_evil376.nt` inside
  the staging directory.
- Deleting the job removes the staged file.
- The import CLI loads incrementally into a new, storage-keyed space.
- A query leaves no result body in the log.

Found while verifying:
- **Fixed:** the CLI's final summary read `quads`, not `quads_inserted`. It
  printed "Done: 1 quads imported", then "Import complete: 0 quads". This is
  unit-tested; the dev image was not rebuilt again for it.
- **Not fixed:** a staged file still outlives its job when the job row goes
  any other way than an explicit delete. Deleting a space removes its jobs by
  `ON DELETE CASCADE`, and the retention cleanup job
  (`process/import_export_cleanup_job.py`) only deletes through an
  object-storage backend. So local staged files are never removed on either
  path. Fix: a sweep that removes staged files whose job no longer exists.

Tests: `tests/unit/test_minor_write_path_fixes_376.py`;
`test_generation_failure_reaches_the_caller.py` now reads the `_detailed`
method.

**Still open:**
- 1-6, 11, 14, 20 and 24.
- The sidecar half of 12: Javalin's request-size limit answers before
  `App.java`'s own check. It needs `config.http.maxRequestSize` raised above
  `MAX_INPUT_SIZE`, and a sidecar image rebuild.
- Staged import files left behind when a space is deleted or a job ages out
  (see above).
- An import that fails part-way still leaves its earlier batches committed
  (7, 9). That is the same shape as `375`.
- 11 and 20 need a decision (refuse, or implement). 14 waits on
  `fts_populator.py`, which has other uncommitted work in progress.

Found during the 2026-12-19 SPARQL feature survey and the 2026-12-21 probes on
the dev stack that reproduced `359`-`375`. None of these has its own issue.
Promote an item to its own issue when it is picked up, or when it turns out to
be worse than it looks here.

"Confirmed" means reproduced on the dev stack on 2026-12-21, in a scratch space.
The host was swapping heavily during those runs, so no timing below counts.
"Code reading" means it has not been run. Tick an item off here when it is fixed.

## Wrong or silently partial answers

1. **Quad CONSTRUCT templates are silently dropped.** Confirmed. A
   `CONSTRUCT { GRAPH ?g { … } }` template (ARQ syntax) returns success with an
   empty graph. A template that mixes plain triples with a `GRAPH` block returns
   the plain triples and drops the quads without saying so. Fix: refuse a quad
   template, or support it.
2. **DESCRIBE ignores FROM / FROM NAMED.** Confirmed: `DESCRIBE ?s FROM <g1>`
   also returned a triple that exists only in `g2`. A `SELECT` with the same
   `FROM` returned only `g1`. Fix: scope the description query to the
   request's dataset.
3. **Multiple USING graphs are not merged.** Confirmed. With two `USING` graphs,
   each pattern is matched in each graph separately, so a pattern that only
   matches across the two graphs finds nothing. One `USING`, and the query
   side's `FROM … FROM`, behave correctly. A related gap is not probed yet:
   when an update has both `WITH` and `USING`, it may pick the wrong one.
4. **The entity graph cache goes stale after some SPARQL updates.** Confirmed.
   After a `DELETE … WHERE` whose subject is bound by the WHERE, `GET` on the
   entity still returns the deleted value. A constant subject does invalidate
   the cache. Not probed: `COPY`, `MOVE`, `ADD`, `CLEAR DEFAULT` and
   `CLEAR NAMED`. By code reading, they miss it too.
5. **Graph names in an `.nq` import are ignored.** Confirmed: every quad lands
   in the import job's target graph.
6. **Incremental import builds no value histograms.** Confirmed. The job API
   and the CLI's default path never build range histograms, and the
   maintenance job only refreshes histograms that already exist. A space loaded
   only that way plans range filters without histograms. Bulk import builds
   them.

## Errors that reach PostgreSQL or the caller badly

7. **FIXED 2026-12-21 (except the half-committed import).** **NUL characters are not refused before PostgreSQL.** Confirmed on every
   write path tried:
   - REST quads: HTTP 500.
   - N-Triples and JSONL import: a job failure carrying PostgreSQL's raw
     `invalid byte sequence for encoding "UTF8": 0x00`, with no term or line
     named.
   - SPARQL UPDATE: `store_failed`, with an asyncpg `ProtocolViolationError` in
     the log.
   - SPARQL query: `error: "insufficient data left in message"`.

   An incremental import with an earlier good batch reports `failed`, but that
   batch stays committed. Fix: refuse U+0000 at every entry point, naming the
   term.
8. **FIXED 2026-12-21.** **A lone surrogate character gives a 500 on REST** (`UnicodeEncodeError`).
   SPARQL refuses it at parse. Fix: refuse it as a domain outcome.
9. **FIXED 2026-12-21 (the message; the committed batches remain).** **Timeouts reach the caller with an empty message.** Confirmed. A
   `TimeoutError` has no text, so REST reports `Error adding triples: ` and an
   import job records `error_message: ""`. A timed-out import also leaves its
   committed batches behind.
10. **FIXED 2026-12-21.** **SPARQL update refusals lose their reason.** Confirmed. Every failure
    reaches the caller as `store_failed`, "Update operation returned false":
    `SERVICE`, plain `LOAD`, the 1,000,000-byte pre-check
    (`jena_sidecar_client.py`), a parse refusal, and a timeout. The reason is
    only in the server log. Fix: carry the reason from `execute_sparql_update`
    up to the response.
11. **`LOAD SILENT` reports success without trying.** Confirmed: it returns
    `updated` with 0 triples loaded (`emit_update.py`). Decide whether to
    refuse it like `SERVICE SILENT` (see `issues/211`), and make it say so.
12. **HALF FIXED 2026-12-21 (the Python client; the sidecar is not).** **An oversized request gets 500 from the sidecar, not 413.** Confirmed by a
    direct call. The HTTP server's body limit answers "Content Too Large" as
    `INTERNAL_ERROR` before `App.java`'s own `INPUT_TOO_LARGE` check runs. The
    Python client's `raise_for_status` also drops the sidecar's reason.
13. **FIXED 2026-12-21.** **An unknown update type maps to `CLEAR <UNKNOWN>`** instead of raising.
    Code reading only.

## Full-text search

14. **One oversized tsvector leaves the whole FTS index unpopulated.** Confirmed.
    On full population, one subject with a 2.2 MB tsvector made the single
    `UPDATE` fail, and every row stayed `tsv IS NULL`, including small ones. The
    API answered "started", and the error appears only in the log
    (`fts_populator.py`). Incremental sync handles the same row correctly: it
    logs the error and keeps the old row. Fix: cap or skip an oversized row per
    subject.

## Import tooling

15. **FIXED 2026-12-21.** **The import CLI cannot import into any newly created space.** Confirmed.
    New spaces are storage-keyed, and the CLI never registers storage keys, so
    it looks for `<space_id>_term` and fails with "Table … does not exist".
16. **FIXED 2026-12-21.** **A successful small import reports `records_done: 0` and "0 quads".**
    Confirmed.
17. **FIXED 2026-12-21.** **Deleting an import job leaves its uploaded file** in the container's
    staging directory. Confirmed.

## Logging, docs and dead code

18. **FIXED 2026-12-21.** **Post-commit derived-table sync and cache failures are logged at DEBUG.**
    Code reading (`sparql_sql_space_impl.py`, after the update commits). Raise
    them to WARNING.
19. **FIXED 2026-12-21.** **The query endpoint logs whole results at INFO.** Code reading
    (`sparql_query_endpoint.py`).
20. **`using_graph_uri`, `using_named_graph_uri` and `graph_uri` on the update
    request are accepted and ignored.** Code reading. Apply them or reject them.
21. **FIXED 2026-12-21.** **The graph-registration watch lacks the `urn:default` carve-out** that
    `graph_registry.py` has (`maintenance_job.py`). Code reading. Also noted in
    `365`.
22. **FIXED 2026-12-21.** **`transfer_utils.HTTPFetcher` will fetch any URL and has no live caller.**
    Code reading. Delete it, or add a deny-list before anything reuses it.
23. **FIXED 2026-12-21.** **The SPARQL docs do not say that only simple entailment is supported.**
    Add that, with the `rdfs:subClassOf*` workaround.
24. **`execute_sparql_update` has no deadlock retry**, and it upserts constant
    template terms unsorted. Code reading. P7, the deadlock probe as written,
    cannot reach the case.

## Leads, not yet defects

- **A 6.3 s event-loop stall lined up with the REST conversion of a 5.5 MB
  body**, which suggests the conversion blocks the server. Re-measure on a quiet
  host before filing.
- **The `rdf_stats` fairness budget may be used up at depth 1** by an open-ended
  predicate family with repeated pairs (e.g. `rdf:_n`). So far only simulated.
  File it only if a real space shows a plan or latency difference.
- **The 5.5 MB literal over REST and N-Triples import timed out at 60 s while the
  host was swapping**, and a 1.49 MB literal succeeded. Re-run on a quiet host
  to find the real limit.

## Tests

None of these items has a test yet. When fixing one, add a test that fails on
the old code. For the items confirmed on the dev stack, the probe script is the
starting point.
