# 359 — N-Triples and N-Quads import failed on any blank node

## Status: FIXED 2026-12-21 (`8f72a5e7`), unit-tested; end-to-end import verified on the dev stack 2026-12-21 (job API N-Triples and N-Quads, CLI incremental, bulk); and on the rebuilt vg test stack 2026-12-27 (job API N-Triples and N-Quads with blank nodes: both complete, all 4 blank-node triples queryable)

## What

From `be56aeb2` (2026-09-04) until `8f72a5e7`, every N-Triples or N-Quads
import that contained a blank node, in any position, failed with
`ValueError: too many values to unpack (expected 4)`. Every release tag from
v0.0.40 through v0.0.51 carries the defect.

Both N-Triples importers were affected: `import_ntriples_bulk` (CLI `--mode
bulk`) and `import_ntriples_incremental` (CLI default and the import job API).
So were the `.nq` files they read. JSONL quads and vital-block imports parse
terms through `_parse_nquads_term_typed`, which returns four values, and were
not affected.

## Evidence

`_classify_node` (`vitalgraph/endpoint/impl/data_import_impl.py`) is typed to
return `(value, term_type, lang, datatype)`. `be56aeb2` ("every format agrees
on a term uuid again") added the datatype and widened every branch to four
values, but the blank-node branch got five:

    return label, "B", None, None, None

All six callers unpack four: pass 1 of the bulk import (`:527`, `:530`), pass 2
of the bulk import (`:745`, `:748`) and the incremental import (`:932`,
`:944`).

Offline, against the pre-fix code, the real pass-1 parser
(`ImportEngine._parse_ntriples_terms`) read a one-line file
`<urn:s> <urn:p> <urn:o> .` and a one-line file `_:b1 <urn:p> <urn:o> .`. The
first gave 1 triple and 4 terms. The second raised the `ValueError`. At HEAD
the second gives 1 triple.

The tests stayed green because none of the import tests used a blank node.
Before the fix, `_:` and `BlankNode` appear in none of
`tests/unit/test_import_formats_agree_on_term_uuids.py`,
`tests/unit/test_import_and_write_agree_on_terms.py`,
`tests/unit/test_import_term_tuple_arity.py`,
`tests/unit/test_import_invalidates_term_cache.py`,
`tests/api/test_import_export_api.py` or the integration import tests.
`test_import_term_tuple_arity.py` checks tuple lengths against INSERT
placeholders, not return arity, so it could not see this either.

## Why it matters

Blank nodes are common in third-party RDF. An RDF 1.2 reifier written in
Turtle and converted to N-Triples is a blank node. The document scoping of
blank-node labels (`issues/076`) lives in this branch, so for over three
months no N-Triples import could reach it.

In the bulk path with `force`, the failure came after the target had been
truncated (see `issues/375`).

## Fix

`8f72a5e7`: the blank-node branch returns the same 4-tuple as the other
branches (`return label, "B", None, None`, now `:274`).

## Tests

- Added: `tests/unit/test_classify_node_arity.py`. It parses a real N-Triples
  document with pyoxigraph (blank subject and object, plain, tagged and typed
  literals, IRI) and checks every node kind unpacks into four values, with and
  without a blank-node scope.
- Not yet run: an end-to-end import of a file with blank nodes, bulk and
  incremental, on the vg test stack rebuilt for this code.
- Gap: no import test of any format uses a blank node through the real import
  paths (`import_ntriples_bulk`, `import_ntriples_incremental`). Add a
  blank-node case to `test_import_formats_agree_on_term_uuids.py`.

## Evidence on the dev stack (2026-12-21)

Dev stack (`vitalgraph-app`, `:8001`), image built 2026-12-21 11:02 UTC from
the working tree. It includes `8f72a5e7` (`return label, "B", None, None` at
`data_import_impl.py:274` and `:374` in the container) and another session's
uncommitted changes. One scratch space, deleted afterwards.

Input, four triples with blank nodes as subject and object:

    _:b1 <urn:p> <urn:o1> .
    <urn:s1> <urn:p> _:b2 .
    _:b1 <urn:q> _:b2 .
    <urn:s2> <urn:p> "lit" .

| path | result | read back with SPARQL |
|---|---|---|
| import job API, `.nt` (incremental) | `completed`, `error_message: null` | 4 rows; `_:b1` and `_:b2` come back as `type: bnode` (`vg…` labels). The join `?b <urn:p> <urn:o1> . ?b <urn:q> ?b2 . <urn:s1> <urn:p> ?b2` returns 1 row, so each label is one node across triples |
| import job API, `.nq`, `file_format: nq` (three lines in a named graph, one in the default graph) | `completed` | same 4 rows and 1 join row, all in the job's target graph |
| CLI `--mode incremental`, `.nt` and `--format nq` | exit 0 | 4 rows, join 1 row |
| bulk (`import_ntriples_bulk(force=True)`, both passes) | `success: True, terms: 9, quads: 4` | 4 rows, join 1 row |
| reification statement node, job API and CLI: `_:st1 rdf:subject <urn:a> .` | `completed` / exit 0 | 1 quad, subject `type: bnode` |

Before the fix, each of these raised `ValueError: too many values to unpack
(expected 4)`.

Found along the way, and not part of this issue:
- **The import CLI cannot import into a keyed space.** Unmodified, `python -m
  vitalgraph.cmd.vitalgraph_import_cmd -s <space> ...` fails with
  `RuntimeError: Table <space_id>_term does not exist. Create the space
  first.` The CLI process never registers storage keys, so `space_prefix`
  falls back to the raw id, and every newly created space is keyed. The CLI
  rows above went through a wrapper that registers the one key and then calls
  the unmodified `main()`. Bulk `force` is not exposed by the CLI and was
  called on `ImportEngine` directly in the app container.
- **An `.nq` file's graph names are ignored.** Every quad lands in the job's
  `graph_uri`; the named graph in the file held 0 quads afterwards.
- **A successful small import reports 0.** The job showed `records_done: 0`,
  and the CLI printed `Import complete: 0 quads`. The incremental engine
  returns `quads_inserted`, which the CLI does not read, and progress is only
  posted per full batch.
