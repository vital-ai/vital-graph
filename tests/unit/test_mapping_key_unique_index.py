"""Every space gets one search / fuzzy mapping per (index, mapping type, type URI)."""
from vitalgraph.db.sparql_sql.space_names import space_prefix
from vitalgraph.db.sparql_sql.sparql_sql_schema import (
    SparqlSQLSchema, mapping_key_index_sql, max_space_id_bytes, split_by_identifier_fit)


def test_new_spaces_get_both_unique_mapping_indexes():
    sid = "acct_space"
    stmts = SparqlSQLSchema().create_space_indexes_sql(sid)
    p = space_prefix(sid)
    for kind in ("search", "fuzzy"):
        want = [s for s in stmts if f"uq_{p}_{kind}_mapping_key" in s]
        assert len(want) == 1
        assert want[0].startswith("CREATE UNIQUE INDEX IF NOT EXISTS")
        assert f"ON {p}_{kind}_mapping (index_name, mapping_type, COALESCE(type_uri, ''))" in want[0]


def test_the_index_names_fit_for_the_longest_space_id():
    sid = "s" * max_space_id_bytes()
    kept, rejected = split_by_identifier_fit(mapping_key_index_sql(sid), "test")
    assert not rejected and len(kept) == 2
