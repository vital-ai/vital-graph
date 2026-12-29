# 379 — NUL text in any route but triples, SPARQL and import still reached PostgreSQL as a 500

## Status: FIXED 2026-12-28, unit-tested; checked end to end on the rebuilt vg test stack

## What

`376` (items 7-8) refused NUL (U+0000) and lone UTF-16 surrogates (U+D800-U+DFFF)
on the three paths that had shown them: the triples endpoint, SPARQL and import.
Every other route passed such text straight to asyncpg. PostgreSQL `text`
cannot hold a NUL and a lone surrogate cannot be encoded as UTF-8, so the
request failed late, as an HTTP 500:

    GET /api/registry/identifiers/lookup?namespace=EMAIL&value=a%40example.com%00
    → 500  asyncpg.exceptions.CharacterNotInRepertoireError:
           invalid byte sequence for encoding "UTF8": 0x00

Seen in a deployment's log, from a client sending a value with a trailing NUL.
Malformed input, so nothing was written or lost, but a client mistake read as a
server fault. The registry router alone has 58 routes, and the same gap is on
every route that takes text: `/objects`, the KG endpoints, search mappings,
spaces, login.

## Fix

One check for every route instead of one per route:
`vitalgraph/api/text_guard_middleware.py`, installed innermost in the app
(`vitalgraphapp_impl._setup_middleware`, before CORS, so CORS headers, metrics
and the request bounds apply to its answer).

- **Checked:** the path; every query parameter name and value; every string in
  a JSON body (keys and values, any depth); form-body names and values.
- **The answer is the 422 FastAPI gives any malformed parameter:**

      {"detail": [{"type": "invalid_text", "loc": ["query", "value"],
                   "msg": "contains a NUL character (U+0000), which cannot be stored"}]}

  The route never runs. The log line names the method, path, location and
  reason, never the text.
- **Cost:** a JSON body is parsed only if its bytes contain a `\u0000` or
  `\uD8xx`-`\uDFxx` escape (one regex pass otherwise). Emoji written as
  surrogate pairs hit the pre-check, parse, and pass.
- **Not read:** multipart uploads, `application/sparql-query`, RDF bodies and
  other content types pass through unbuffered. Their routes keep the `376`
  checks, and buffering an upload here would hold it in memory. Malformed JSON
  is passed through to the route's own handling, as before.

**Behaviour change:** where `376` answered HTTP 200 `invalid_request` for a NUL
in a JSON triples body, or in a SPARQL query sent as a form or `?query=`
parameter, the guard now answers 422 first. A SPARQL query or update sent as
`application/sparql-query` / `-update` still gets `376`'s answer.

## Tests

- `tests/unit/api/test_text_guard_middleware.py`: the lookup that was a 500,
  path, nested JSON keys and values, lone high and low surrogates, form bodies,
  behind `RequestBoundsMiddleware`; and unchanged pass-through for ordinary
  bodies, emoji in either JSON encoding, an escaped backslash before `u0000`,
  malformed JSON, and an unread N-Triples body.
- End to end on the rebuilt vg test stack: see the Verified section.

## Verified on the rebuilt vg test stack, 2026-12-28

9 of 9 requests against the server on :8002:

| request | answer |
|---|---|
| `GET /api/registry/identifiers/lookup?…&value=a%40example.com%00` (was the 500) | 422, `loc: ["query", "value"]` |
| the same lookup with a clean value | 200 `not_found`, as before |
| `POST /api/registry/identifiers/lookup-batch`, NUL in a pair's value | 422, `loc: ["body", "pairs", 0, "value"]` |
| the same with a lone surrogate | 422, "lone surrogate" |
| the same with an emoji as an escaped surrogate pair | 200, as before |
| `GET /api/spaces/ab%00c` | 422, `loc: ["path"]` |
| `POST /api/login` form with a NUL in the username | 422, `loc: ["body", "username"]` |
| `POST /api/login` with clean credentials | 200, token |
| SPARQL `?query=` containing a NUL | 422, `loc: ["query", "query"]` |
