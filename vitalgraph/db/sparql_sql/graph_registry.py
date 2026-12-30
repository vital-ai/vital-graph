"""Register the graphs a space's quads actually use.

`issues/116`. Graph registration is implicit on three impl functions —
`add_rdf_quad`, `add_rdf_quads_batch`, `add_rdf_quads_batch_bulk`, all of which
call `_ensure_graphs_registered`. Any path that lands quads another way skips
it, and the catalog then describes less than the space holds: the data is
queryable by naming the URI, so anything hardcoding the graph works, while
everything that LISTS graphs sees nothing.

Two paths did exactly that. `scripts/load_wordnet_csv.py` COPYed 31M quads
across three fixtures with no catalog row, and `bulk_export.import_space`
copied a whole space in and registered nothing.

DERIVED FROM THE DATA, never from a parameter. A caller saying which graph it
*meant* to write can be wrong — it was, in both cases, by omission. The
contexts present in the quads cannot be.

One carve-out, declared here because "derive from the data" is otherwise
absolute: the context backing the DEFAULT graph is skipped. It is a storage
detail rather than a graph a user made, and registering it put `urn:default`
in every listing of "the graphs in this space" (`named_graph_semantics` §4.2).
"""

from __future__ import annotations

import logging

from .default_graph import DEFAULT_GRAPH_URI
from .space_names import space_prefix
from .sparql_sql_schema import SparqlSQLSchema

logger = logging.getLogger(__name__)


def distinct_contexts_sql(quad_table: str) -> str:
    """The distinct `context_uuid`s of *quad_table*, one index descent each.

    `SELECT DISTINCT context_uuid FROM quad` reads every quad (or every entry of
    an index leading with the context): over a million pages on a large space,
    which holds one graph, or a few dozen. This walks `quad_ctx_pred`
    (context, predicate, object) from one context to the next instead
    (a "loose index scan"), so the cost is the number of graphs, not of quads.
    Each step is `ORDER BY context_uuid LIMIT 1`, which a partitioned table
    answers with a Merge Append over its partitions' indexes.

    Needs that index: without it each step is a scan. Callers check with
    `contexts_index_ready` and keep the plain DISTINCT otherwise.
    """
    return f"""
        WITH RECURSIVE c(u) AS (
            (SELECT context_uuid FROM {quad_table} ORDER BY context_uuid LIMIT 1)
            UNION ALL
            SELECT (SELECT q.context_uuid FROM {quad_table} q
                     WHERE q.context_uuid > c.u ORDER BY q.context_uuid LIMIT 1)
            FROM c WHERE c.u IS NOT NULL)
        SELECT u AS context_uuid FROM c WHERE u IS NOT NULL"""


async def contexts_index_ready(conn, space_id: str) -> bool:
    """True when the space's `quad_ctx_pred` index exists and is valid.

    A bulk import drops a space's secondary indexes while it loads, and a
    cancelled concurrent build leaves one INVALID; either way the walk in
    `distinct_contexts_sql` would scan the table once per graph.
    """
    try:
        return bool(await conn.fetchval(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = $1", f"idx_{space_prefix(space_id)}_quad_ctx_pred"))
    except Exception:
        return False


async def distinct_contexts_from(conn, space_id: str, quad_table: str) -> str:
    """The SQL for a space's distinct contexts: the index walk when it can run."""
    if await contexts_index_ready(conn, space_id):
        return distinct_contexts_sql(quad_table)
    return f"SELECT DISTINCT context_uuid FROM {quad_table}"


async def register_graphs_from_data(conn, space_id: str) -> int:
    """Insert a `graph` row for every context present in the space's quads.

    Idempotent — existing rows are left alone, so this is safe to call after
    any write. Runs on the caller's connection and inside its transaction.
    Returns the number of graphs newly registered.
    """
    t = SparqlSQLSchema.get_table_names(space_id)
    quad, term = t["rdf_quad"], t["term"]
    contexts = await distinct_contexts_from(conn, space_id, quad)

    result = await conn.execute(
        f"""
        INSERT INTO graph (space_id, graph_uri, graph_name, created_time)
        SELECT $1, tm.term_text, tm.term_text, now()
        FROM ({contexts}) c
        JOIN {term} tm ON tm.term_uuid = c.context_uuid
        WHERE tm.term_text <> '{DEFAULT_GRAPH_URI}'
        ON CONFLICT (space_id, graph_uri) DO NOTHING
        """,
        space_id,
    )
    # asyncpg returns "INSERT 0 <n>"
    try:
        n = int(str(result).split()[-1])
    except (ValueError, IndexError):
        n = 0
    if n:
        logger.info("register_graphs_from_data(%s): registered %d graph(s)",
                    space_id, n)
    return n
