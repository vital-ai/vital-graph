"""`_classify_node` returns a 4-tuple for EVERY node kind, blank nodes included.

Its six callers in `data_import_impl.py` all unpack exactly four values. From
`be56aeb2` (2026-09-04) to this fix, the blank-node branch returned FIVE, so
every N-Triples / N-Quads import containing a blank node, in any position,
failed with `ValueError: too many values to unpack`. The other import tests
never used a blank node, so nothing caught it.

This drives a real pyoxigraph parse rather than hand-built nodes, so the node
kinds are the ones the import paths actually see.
"""

from __future__ import annotations

import pytest
from pyoxigraph import RdfFormat, parse

from vitalgraph.endpoint.impl.data_import_impl import _classify_node

SCOPE = "urn:graph:g\x00file.nt"

DOC = b"""\
_:a <http://example/p> _:b .
<http://example/s> <http://example/p> "plain" .
<http://example/s> <http://example/p> "hi"@en .
<http://example/s> <http://example/p> "5"^^<http://www.w3.org/2001/XMLSchema#integer> .
<http://example/s> <http://example/p> <http://example/o> .
"""


def _nodes():
    for t in parse(DOC, format=RdfFormat.N_TRIPLES):
        yield t.subject
        yield t.object


@pytest.mark.parametrize("scope", [SCOPE, None], ids=["scoped", "unscoped"])
def test_every_node_kind_unpacks_into_four(scope):
    for node in _nodes():
        value, term_type, lang, dt = _classify_node(node, scope)
        assert term_type in ("U", "L", "B"), (node, term_type)


def test_a_blank_node_is_a_blank_node_with_no_lang_or_datatype():
    subject = next(iter(parse(DOC, format=RdfFormat.N_TRIPLES))).subject
    value, term_type, lang, dt = _classify_node(subject, SCOPE)
    assert term_type == "B"
    assert lang is None and dt is None
    assert value  # scoped to the document: a skolem label, not the raw "a"
