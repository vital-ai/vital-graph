"""Units of the batch identifier work that need no database.

Plan: planning/planning_entity_registry/batch_identifier_endpoints_plan.md.
"""

from __future__ import annotations

import asyncio

import pytest

from vitalgraph.entity_registry.entity_identifier_batch_ops import (
    AMBIGUOUS, CYCLE, DELETED_END, DEPTH_LIMIT, LIMITS, RESOLVED, IdentifierBatchMixin)
from vitalgraph.entity_registry.entity_identifier_ops import (
    PER_ENTITY_INDEX, PER_ENTITY_INDEX_SQL, DECLARED_INDEX_PREFIX, dedupe_identifier_inputs,
    validate_identifier_input)
from vitalgraph.entity_registry.entity_same_as_ops import MAX_RESOLVE_DEPTH


def test_dedupe_keeps_first_and_promotes_primary():
    out = dedupe_identifier_inputs([
        {"identifier_namespace": "A", "identifier_value": "1", "notes": "first"},
        {"identifier_namespace": "A", "identifier_value": "2"},
        {"identifier_namespace": "A", "identifier_value": "1", "is_primary": True, "notes": "second"},
    ])
    assert [(i["identifier_value"], i.get("is_primary"), i.get("notes")) for i in out] == [
        ("1", True, "first"), ("2", None, None)]


def test_dedupe_with_import_keys():
    out = dedupe_identifier_inputs([{"namespace": "A", "value": "1"}] * 3, "namespace", "value")
    assert out == [{"namespace": "A", "value": "1"}]


@pytest.mark.parametrize("ns,value", [("", "1"), ("A", ""), ("x" * 256, "1"), ("A", "x" * 501)])
def test_validate_rejects_what_the_table_cannot_hold(ns, value):
    with pytest.raises(ValueError):
        validate_identifier_input(ns, value)


def test_validate_accepts_the_widths():
    validate_identifier_input("x" * 255, "y" * 500)


def test_the_index_name_is_not_a_declaration_or_a_dropped_name():
    assert not PER_ENTITY_INDEX.startswith(DECLARED_INDEX_PREFIX)
    assert PER_ENTITY_INDEX != "uq_entity_ns_value_active"
    assert "CONCURRENTLY" in PER_ENTITY_INDEX_SQL and "status = 'active'" in PER_ENTITY_INDEX_SQL


def test_one_pair_always_fits_the_budgets():
    """G8: 100 holders + 100 canonical entities, 100 identifiers each, fits."""
    per_pair = LIMITS["max_entities_per_pair"]["max"]
    per_entity = LIMITS["max_identifiers_per_entity"]["max"]
    assert per_pair <= LIMITS["max_matches_per_response"]
    assert 2 * per_pair * per_entity <= LIMITS["max_identifiers_per_response"]


class _FakeConn:
    """Answers the classifier's two queries from in-memory links and statuses."""

    def __init__(self, links, statuses):
        self.links, self.statuses = links, statuses

    async def fetch(self, sql, ids):
        if "entity_same_as" in sql:
            return [{"source_entity_id": s, "target_entity_id": t}
                    for s, t in self.links if s in ids]
        return [{"entity_id": e} for e in ids if self.statuses.get(e) == "deleted"]


def _classify(links, seeds, statuses=None):
    conn = _FakeConn(links, statuses or {})
    return asyncio.run(IdentifierBatchMixin()._classify_merge_chains(conn, seeds))


def test_classifier_outcomes():
    chain11 = [(f"d{i}", f"d{i + 1}") for i in range(MAX_RESOLVE_DEPTH + 1)]
    chain10 = [(f"k{i}", f"k{i + 1}") for i in range(MAX_RESOLVE_DEPTH)]
    links = ([("a", "b"), ("b", "c")]                  # resolved -> c
             + [("m", "x"), ("m", "y")]                # ambiguous at the seed
             + [("n", "m")]                            # ambiguous further along
             + [("p", "q"), ("q", "p")]                # cycle
             + [("r", "z")]                            # ends at a deleted entity
             + chain11 + chain10)
    out = _classify(links, ["a", "m", "n", "p", "r", "d0", "k0", "s"], {"z": "deleted"})
    assert out["a"] == (RESOLVED, "c")
    assert out["m"] == (AMBIGUOUS, None) and out["n"] == (AMBIGUOUS, None)
    assert out["p"] == (CYCLE, None)
    assert out["r"] == (DELETED_END, None)
    assert out["d0"] == (DEPTH_LIMIT, None)
    assert out["k0"] == (RESOLVED, f"k{MAX_RESOLVE_DEPTH}"), "exactly the depth resolve_entity follows"
    assert out["s"] == (RESOLVED, "s"), "no outgoing link: itself, as resolve_entity answers"
