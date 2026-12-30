"""The edge table has no single-column (edge_uuid) index — issues/381.

The primary key (edge_uuid, context_uuid) leads with the same column, so the
schema no longer creates `idx_{space}_edge_edge`, and the redundant-index
migration drops it on existing spaces, but only where the edge pkey is valid.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os

from vitalgraph.db.sparql_sql.sparql_sql_schema import SparqlSQLSchema

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts",
                     "migrate_drop_redundant_quad_indexes.py")
_spec = importlib.util.spec_from_file_location("migrate_drop_edge", _PATH)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def test_the_schema_creates_no_edge_uuid_only_index():
    stmts = SparqlSQLSchema().create_space_indexes_sql("abc")
    assert not [s for s in stmts if "_edge_edge" in s]
    assert not [s for s in stmts if s.rstrip().endswith("(edge_uuid)")]


def test_the_edge_pkey_still_leads_with_edge_uuid():
    tables = "\n".join(SparqlSQLSchema().create_space_tables_sql("abc"))
    assert "PRIMARY KEY (edge_uuid, context_uuid)" in tables


class _Conn:
    """The catalog rows `plan` reads, and which indexes are valid."""

    def __init__(self, names, valid):
        self.names, self.valid = names, valid

    async def fetch(self, sql):
        import re
        pat = re.search(r"relname ~ '([^']+)'", sql).group(1)
        return [{"idx": n, "partitioned": False, "scans": 0, "size": "1 MB"}
                for n in self.names if re.match(pat, n)]

    async def fetchval(self, sql, name):
        return name in self.valid


def test_edge_edge_is_a_candidate_covered_by_the_edge_pkey():
    conn = _Conn(["idx_vgs_ab_edge_edge", "idx_vgs_ab_edge_src_dst", "idx_vgs_ab_edge_ctx"],
                 valid={"vgs_ab_edge_pkey"})
    items = asyncio.run(M.plan(conn, None))
    assert items == [("vgs_ab", "idx_vgs_ab_edge_edge", "1 MB", 0, "vgs_ab_edge_pkey", False)]


def test_edge_edge_is_kept_when_the_edge_pkey_is_not_valid():
    conn = _Conn(["idx_vgs_ab_edge_edge"], valid=set())
    (item,) = asyncio.run(M.plan(conn, None))
    assert item[1] == "idx_vgs_ab_edge_edge" and item[4] is None


def test_the_space_filter_applies_to_the_edge_index():
    conn = _Conn(["idx_vgs_ab_edge_edge", "idx_vgs_cd_edge_edge"],
                 valid={"vgs_ab_edge_pkey", "vgs_cd_edge_pkey"})
    items = asyncio.run(M.plan(conn, "vgs_cd"))
    assert [i[1] for i in items] == ["idx_vgs_cd_edge_edge"]
