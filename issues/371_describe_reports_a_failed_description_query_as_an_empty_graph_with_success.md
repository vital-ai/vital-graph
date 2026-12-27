# 371 — DESCRIBE reports a failed description query as an empty graph with success

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading). Reproduced on the dev stack 2026-12-21: a DESCRIBE of 20,000 targets returned HTTP 200, `triples: []`, `error: null`.

## What

DESCRIBE runs in two steps. The WHERE finds the targets. Then
`_describe_triples` builds a second SPARQL query,
`SELECT ?s ?p ?o WHERE { VALUES ?s { <t1> <t2> … } ?s ?p ?o }`, and runs it
through `execute_sparql_query`.

`execute_sparql_query` reports failure as
`{'success': False, 'results': {'bindings': []}, 'error': …}`.
`_describe_triples` never reads `success`. Any failure of the description query
(statement timeout, pool exhaustion, the sidecar refusing the text) becomes an
empty list of triples. The outer DESCRIBE result was built with
`'success': True` before this call, so the caller gets success and an empty
graph.

This is the `issues/082` shape (an outage read as "no triples").
`query_quads` in the same file guards against exactly this; `_describe_triples`
does not.

## Evidence

All at HEAD, `vitalgraph/db/sparql_sql/sparql_sql_space_impl.py`.

- `:3124` builds the description query; `:3125` runs it;
  `:3128` reads `sub.get('results', {}).get('bindings', [])` with no check of
  `sub['success']`.
- `:3019-3025` sets the outer `'success': True`; `:3045-3049` calls
  `_describe_triples` for DESCRIBE and returns that result.
- Failure shape: `:2787` (sidecar compile error) and `:3079` (any exception),
  both `success: False` with empty bindings.
- The guard that is missing here: `query_quads`, `:3183-3197`, raises when
  `success is False`.

**A deterministic trigger.** The description query's text grows with the number
of targets. The Jena sidecar refuses a request body over `MAX_INPUT_SIZE`,
default 1,048,576 (`vitalgraph-jena-sidecar/.../App.java:23`, `:48-52`,
`INPUT_TOO_LARGE`, HTTP 413; the same value in `docker-compose.yml:63`). At about
80 bytes per IRI that is roughly 13,000 targets. Any
`DESCRIBE ?s WHERE { ?s a :Common }` over a common type can reach it. The
expected outcome today: `success: true`, `triples: []`, and the refusal only in
the server log.

## Why it matters

A caller cannot tell "these resources have no triples" from "the lookup
failed". The larger the DESCRIBE, the more likely it fails, and the more
plausible an empty answer looks wrong only in hindsight.

## Options

1. **Propagate the failure.** In `_describe_triples`, raise if
   `sub.get('success') is False` (as `query_quads` does). The outer `except`
   then returns `success: False` with the error, and keeps `timed_out`. Small;
   do this first.
2. **Remove the size limit.** Resolve the targets by term uuid in SQL instead of
   building SPARQL text with a VALUES list. That also removes the drop of
   targets whose IRIs contain characters that cannot be interpolated
   (`:3102-3109`). Larger.
3. Batch the targets into several description queries under the cap. Works
   around the size limit only; still needs option 1.

## Tests

- Unit: stub `execute_sparql_query` to return `success: False` for the
  description query. Assert the DESCRIBE result is `success: False` with the
  error, not an empty graph.
- Integration: DESCRIBE over enough targets to exceed `MAX_INPUT_SIZE` (or a
  test sidecar with a small `MAX_INPUT_SIZE`). Assert an explicit failure, or
  all triples once option 2 or 3 lands.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app` on :8001, image built 2026-12-21 from the working
tree; dev sidecar image of 2026-12-14, `MAX_INPUT_SIZE=1048576`,
`REQUEST_TIMEOUT_MS=10000`). A scratch space created and deleted through the
REST API.

- Loaded 20,000 triples `<urn:dc:subject:{56 x 'a'}:{8 hex}:{00000..19999}> <urn:dc:p-H> "v"`
  in one graph, 1,000 per `INSERT DATA`. `SELECT (COUNT(*) …)` = 20000.
- `DESCRIBE ?s WHERE { ?s <urn:dc:p-H> "v" } LIMIT 100` → HTTP 200, 100 triples.
- `DESCRIBE ?s WHERE { ?s <urn:dc:p-H> "v" }` → **HTTP 200 after 28.8 s,
  `triples: []`, `error: null`.** The description query's text is about
  1.78 MB.
- Server log for that request: `execute_sparql_query(<space>) failed:` and
  `failed_query {"error": "ReadTimeout: ", "sparql": "SELECT ?s ?p ?o WHERE { VALUES ?s { <urn:dc:subject:…`.
  The failure was reported to the log and nowhere else.

What actually failed differs from the prediction above. It was not a 413
`INPUT_TOO_LARGE`:

- Through the server, the sidecar client gave up at its 10 s read timeout
  (`jena_sidecar_client.py`, `DEFAULT_TIMEOUT = 10.0`). The sidecar logged
  `Compiled SPARQL in 11104ms` about a second later.
- The same 1.78 MB request body sent straight to the dev sidecar's
  `/v1/sparql/compile` came back as **HTTP 500, `INTERNAL_ERROR`,
  "Content Too Large"** after 5 s. That is the HTTP server's own body limit,
  not the application's 413 check.

So two different failures (a client timeout and a sidecar body-size rejection)
end the same way: an empty graph reported as success. Option 1 covers both. The
trigger is large DESCRIBEs, not only ones over 1 MiB: a description query that
the sidecar takes more than 10 s to compile fails the same way.

The server stayed healthy (`/health` ok before and after).
