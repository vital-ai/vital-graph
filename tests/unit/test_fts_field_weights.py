"""FTS field weighting (`vitalgraph/db/sparql_sql/fts_weights.py`).

A mapping property may carry a weight A-D. When a rule weights anything above
D, the FTS row also stores per-weight texts and the trigger builds a weighted
tsvector, so a name match outranks a description match in full-text mode.
Unweighted indexes, unmigrated tables and hybrid search must be unchanged.
"""
from __future__ import annotations

import asyncio

import pytest

from vitalgraph.db.jena_sparql.jena_types import (
    ExprFunction, ExprValue, ExprVar, LiteralNode,
)
from vitalgraph.db.sparql_sql import fts_weights as W
from vitalgraph.db.sparql_sql.fts_languages import tsvector_expr
from vitalgraph.db.sparql_sql.sparql_sql_schema import SparqlSQLSchema
from vitalgraph.entity_registry.entity_registry_vector_populator import (
    build_entity_search_text, build_entity_weighted_texts,
)
from vitalgraph.vectorization.search_text_builder import (
    MappingRule, build_search_text, build_weighted_search_texts,
)

NAME = "http://vital.ai/ontology/vital-core#hasName"
DESC = "http://vital.ai/ontology/haley-ai-kg#hasKGraphDescription"
OTHER = "http://example.org/other"


def _rule(weights=None, source_type="properties", uris=(NAME, DESC)):
    return MappingRule(source_type=source_type, include_uris=list(uris),
                       weights=dict(weights or {}))


PROPS = [(NAME, "Certainty"), (DESC, "How certain a cognizer is"), (OTHER, "ignored")]


# -- weights -----------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [("a", "A"), (" B ", "B"), ("D", "D"),
                                      (None, None), ("", None)])
def test_normalize_weight(raw, want):
    assert W.normalize_weight(raw) == want


@pytest.mark.parametrize("bad", ["E", "AB", "1", 3])
def test_normalize_weight_refuses_anything_else(bad):
    with pytest.raises(W.InvalidFtsWeight):
        W.normalize_weight(bad)


def test_all_d_is_not_weighted():
    # Every lexeme is D either way, so the stored tsvector would not change.
    assert not W.is_weighted({})
    assert not W.is_weighted({NAME: "D", DESC: "D"})
    assert W.is_weighted({NAME: "A"})


# -- search texts --------------------------------------------------------------

def test_unweighted_rule_writes_no_weighted_texts():
    text, weighted = build_weighted_search_texts(PROPS, _rule())
    assert weighted is None
    assert text == build_search_text(PROPS, _rule())


def test_weighted_rule_splits_by_weight_and_keeps_search_text():
    rule = _rule({NAME: "A", DESC: "B"})
    text, weighted = build_weighted_search_texts(PROPS, rule)
    # search_text (display, embedding) is unchanged by weights.
    assert text == "Certainty. How certain a cognizer is"
    assert weighted == ["Certainty", "How certain a cognizer is", "", ""]


def test_unlisted_properties_and_type_description_go_to_d():
    rule = _rule({NAME: "A"}, source_type="properties_type")
    text, weighted = build_weighted_search_texts(PROPS, rule, type_description="A type")
    assert text == "Certainty. How certain a cognizer is. A type"
    assert weighted == ["Certainty", "", "", "How certain a cognizer is. A type"]


def test_weighted_texts_hold_the_same_parts_as_search_text():
    # Same words in, so weighting re-ranks and never changes what matches.
    rule = _rule({DESC: "C"}, uris=())  # no explicit includes: every property
    text, weighted = build_weighted_search_texts(PROPS, rule)
    def words(t):
        return sorted(t.replace(".", " ").split())
    assert words(" ".join(weighted)) == words(text)


def test_modes_without_per_property_parts_stay_unweighted():
    for mode in ("default", "type_description"):
        _, weighted = build_weighted_search_texts(
            PROPS, _rule({NAME: "A"}, source_type=mode), type_description="T")
        assert weighted is None
    assert build_weighted_search_texts(PROPS, None)[1] is None


def test_include_pred_name_prefix_stays_with_its_weight():
    rule = _rule({NAME: "A"})
    rule.include_pred_name = True
    _, weighted = build_weighted_search_texts(PROPS, rule)
    assert weighted[0] == "has Name Certainty"


# -- SQL -------------------------------------------------------------------------

def test_unweighted_expression_is_byte_identical():
    for langs in (["english"], ["english", "spanish"]):
        assert (W.tsv_expr(langs, "NEW.", weighted=False)
                == tsvector_expr(langs, "COALESCE(NEW.search_text, '')"))
        assert (SparqlSQLSchema.build_tsv_batch_expr(langs)
                == tsvector_expr(langs, "COALESCE(search_text, '')"))


def test_weighted_expression_falls_back_when_the_row_has_no_weights():
    expr = W.tsv_expr(["english"], "NEW.")
    assert expr.startswith("CASE WHEN NEW.search_text_weighted IS NULL THEN "
                           "to_tsvector('english'::regconfig, COALESCE(NEW.search_text, ''))")
    for i, w in enumerate("ABCD", start=1):
        assert (f"setweight(to_tsvector('english'::regconfig, "
                f"COALESCE(NEW.search_text_weighted[{i}], '')), '{w}')") in expr


def test_weighted_texts_are_used_only_while_the_fingerprint_matches():
    # A writer that rewrites search_text alone (an older server after a
    # rollback) must get the row indexed from that text, not the stale array.
    expr = W.tsv_expr(["english"], "NEW.")
    fp = W.fingerprint_sql("NEW.search_text")
    assert (f"WHEN NEW.search_text_weighted[{W.FINGERPRINT_INDEX}] IS DISTINCT FROM {fp} "
            f"THEN to_tsvector('english'::regconfig, COALESCE(NEW.search_text, ''))") in expr
    # The NULL arm comes first, so an unweighted row never hashes.
    assert expr.index("IS NULL THEN") < expr.index("sha256(")


def test_writers_stamp_the_fingerprint_of_the_stored_text():
    from vitalgraph.vectorization.fts_populator import UPSERT_FTS_WEIGHTED_SQL
    sql = UPSERT_FTS_WEIGHTED_SQL.format(fts_table="t")
    assert W.stamped_sql("$4::text[]", "$3::text") in sql
    assert W.fingerprint_sql("$3::text") in W.stamped_sql("$4::text[]", "$3::text")
    assert W.FINGERPRINT_INDEX == len(W.WEIGHT_CLASSES) + 1


def test_the_migration_replaces_a_trigger_without_the_fingerprint():
    from vitalgraph.db.migrations.migrate_fts_field_weights import _is_current_body
    old = "BEGIN NEW.tsv := CASE WHEN NEW.search_text_weighted IS NULL THEN x ELSE y END; END"
    assert not _is_current_body(old)
    assert not _is_current_body(None)
    assert _is_current_body(W.tsv_expr(["english"], "NEW."))


def test_batch_expression_reads_through_the_qualifier():
    expr = SparqlSQLSchema.build_tsv_batch_expr(["english"], "t.search_text", weighted=True)
    assert "t.search_text_weighted[1]" in expr and "COALESCE(t.search_text, '')" in expr
    with pytest.raises(ValueError):
        SparqlSQLSchema.build_tsv_batch_expr(["english"], "t.txt", weighted=True)


def test_new_tables_get_the_column_and_a_trigger_on_both_columns():
    sql = "\n".join(SparqlSQLSchema().create_fts_data_table_sql("sp", "idx", ["english"]))
    assert "search_text_weighted TEXT[]" in sql
    assert "BEFORE INSERT OR UPDATE OF search_text, search_text_weighted" in sql
    assert "NEW.search_text_weighted" in sql


def test_unmigrated_trigger_never_names_the_column():
    # PL/pgSQL resolves NEW.x when the trigger fires: naming a missing column
    # would fail every write to the table.
    sql = "\n".join(SparqlSQLSchema().fts_trigger_sql("sp", "idx", ["english"], weighted=False))
    assert "search_text_weighted" not in sql
    assert "BEFORE INSERT OR UPDATE OF search_text ON" in sql


# -- hybrid stays unweighted --------------------------------------------------------

class _Ctx:
    def __init__(self):
        self.space_id = "test_space"
        self.graph_lock_uri = None
        self.fts_index_meta = {"idx": {"languages": ["english"]}}
        self.types = _Types()
        self.vg_hints = {}


class _Types:
    def get(self, var):
        class I:
            uuid_col = "v0__uuid"
        return I()


def _call(fn, *extra):
    return ExprFunction(name="", function_iri=fn, args=[
        ExprVar(var="s"), ExprValue(node=LiteralNode(value="certain")),
        ExprValue(node=LiteralNode(value="idx"))]
        + [ExprValue(node=LiteralNode(value=x)) for x in extra])


def test_text_search_ranks_with_the_stored_weights():
    from vitalgraph.db.sparql_sql.vg_functions import VG_TEXT_SEARCH, text_search_sql
    sql = text_search_sql(_call(VG_TEXT_SEARCH), _Ctx())
    assert "ts_rank_cd(tsv, websearch_to_tsquery" in sql
    assert W.EQUAL_RANK_WEIGHTS not in sql


def test_hybrid_search_ranks_every_weight_alike():
    from vitalgraph.db.sparql_sql.vg_functions import VG_HYBRID_SEARCH, hybrid_search_sql
    sql, _ = hybrid_search_sql(_call(VG_HYBRID_SEARCH, "0.5"), _Ctx())
    assert f"ts_rank_cd({W.EQUAL_RANK_WEIGHTS}, f.tsv, " in sql


# -- column detection ----------------------------------------------------------------

class _CatalogConn:
    def __init__(self, present):
        self.present, self.calls = present, 0

    async def fetchval(self, sql, *args):
        self.calls += 1
        return 1 if self.present else None


def test_present_column_is_cached_for_good_absent_is_rechecked(monkeypatch):
    W._column_cache.clear()
    conn = _CatalogConn(True)
    assert asyncio.run(W.has_column(conn, "t_present", "c"))
    assert asyncio.run(W.has_column(conn, "t_present", "c"))
    assert conn.calls == 1
    gone = _CatalogConn(False)
    assert not asyncio.run(W.has_column(gone, "t_absent", "c"))
    assert not asyncio.run(W.has_column(gone, "t_absent", "c"))
    assert gone.calls == 1
    monkeypatch.setattr(W, "_ABSENT_TTL", -1.0)
    gone.present = True
    assert asyncio.run(W.has_column(gone, "t_absent", "c"))


# -- entity registry ---------------------------------------------------------------------

def test_registry_name_is_a_and_aliases_b():
    entity = {"primary_name": "Acme Corp", "type_label": "Business",
              "description": "Makes anvils", "aliases_text": "Acme|ACME Inc",
              "locality": "Springfield", "country": "US"}
    a, b, c, d = build_entity_weighted_texts(entity)
    assert a == "Acme Corp"
    assert b == "Acme | ACME Inc"
    assert c == ""
    assert "Acme Corp" not in d and "Aliases" not in d
    assert "Makes anvils" in d and "Springfield" in d and "Business" in d
    full = build_entity_search_text(entity)
    for word in ("Acme", "Corp", "anvils", "Springfield", "Business", "Inc"):
        assert word in full and word in " ".join((a, b, c, d))


def test_registry_entity_without_name_or_aliases():
    a, b, c, d = build_entity_weighted_texts({"description": "Only text"})
    assert (a, b, c) == ("", "", "") and d == "Only text"
