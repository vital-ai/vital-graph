"""
Pure-PostgreSQL space backend using the V2 SPARQL-to-SQL pipeline.

SPARQL queries and updates are compiled by the
Jena sidecar into an algebra, then translated to SQL and executed
directly against PostgreSQL.

Implements ``SpaceBackendInterface`` and ``SparqlBackendInterface``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple, Union

from rdflib import URIRef, Literal, BNode
from rdflib.term import Identifier

from ..space_backend_interface import SpaceBackendInterface, SparqlBackendInterface
from .sparql_sql_db_impl import SparqlSQLDbImpl
from .sparql_sql_db_objects import SparqlSQLDbObjects
from .conn_scope import write_conn
from .default_graph import is_default_graph
from .sparql_sql_schema import SparqlSQLSchema, STANDARD_DATATYPES
from .compile_cache import SparqlCompileCache
from .generator import invalidate_datatype_cache
from . import db_provider
from .uri_limit import check_uri
from .space_names import space_id_for_prefix, space_prefix
from ...utils.exception_detail import describe_exception

logger = logging.getLogger(__name__)

def _lexical_form(value: Any, datatype: Optional[str]) -> str:
    """The literal's lexical form, as the caller should see it.

    Delegates to `sql_type_binding.normalize_numeric`, which is where the rule
    lives. Written inline here first and then moved: two copies of one
    formatting rule is how the regex flag mapping let a performance heuristic
    change query semantics, and the DAWG path goes through the shared function
    rather than this one — so an inline copy here would have fixed the binding
    builder nobody was measuring.
    """
    from .sql_type_binding import normalize_numeric
    if isinstance(value, float) and datatype:
        return normalize_numeric(value, datatype)
    return str(value)

# Module-level shared compile cache (space-independent, sidecar compilation
# depends only on SPARQL structure, not on which space is queried).
_compile_cache = SparqlCompileCache(maxsize=512)

# Deterministic UUID namespace for term identity. This is `uuid.NAMESPACE_DNS`,
# the standard RFC 4122 constant — NOT a VitalGraph-specific namespace, despite
# the name. Spelled as a literal so the value is visible at the point of use.
# Changing it reassigns every term uuid in every space; see `_generate_term_uuid`
# for the full wire format and the two known divergences.
_VITALGRAPH_NS = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')

# Read-path fence, enforced by PostgreSQL rather than by the client.
#
# asyncpg's `command_timeout` already cancels a slow query, but it fires from an
# event-loop callback: if the loop stalls — `utils/event_loop_monitor.py` exists
# because that is a live concern — or the worker is killed mid-query, the
# callback never runs and the query is genuinely unbounded. PostgreSQL will not
# notice a dead client on a long SELECT until it tries to return rows. A real
# `statement_timeout` is enforced by the backend regardless of client health.
# See issues/044 gap 5.
#
# Deliberately BELOW asyncpg's 60s command_timeout, which issues/044 gap 3
# records as being ordered backwards against the client's own 60s per-attempt
# budget: whoever fires first should be the server, so the client gets a real
# error to surface instead of abandoning a query that keeps running.
#
# READ PATH ONLY. It is applied where SPARQL SELECT executes, not on the pool,
# so bulk load and index rebuild — which share that pool — are untouched.
# Bounding those by a read-shaped timeout is a live risk on a large load, not a
# hypothetical one (issues/044 records COPY already being capped at 60s by
# command_timeout).
_READ_STATEMENT_TIMEOUT_MS_DEFAULT = 55_000


def _read_statement_timeout_ms() -> int:
    """Milliseconds for the read-path `statement_timeout`.

    Overridable with `VITALGRAPH_READ_STATEMENT_TIMEOUT_MS` so an operator can
    raise it for a deliberately long analytical query without a code change. A
    value of 0 disables the fence, which is what an offline job wants and what a
    served request never should.
    """
    raw = os.environ.get("VITALGRAPH_READ_STATEMENT_TIMEOUT_MS")
    if raw is None:
        return _READ_STATEMENT_TIMEOUT_MS_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("VITALGRAPH_READ_STATEMENT_TIMEOUT_MS=%r is not an "
                       "integer; using %d", raw, _READ_STATEMENT_TIMEOUT_MS_DEFAULT)
        return _READ_STATEMENT_TIMEOUT_MS_DEFAULT


async def _apply_join_order(conn, gen) -> None:
    """Keep the written join order when the generator chose it (`issues/293`).

    `gen.fixed_join_order` is set only where the generator's cardinality model
    predicted its order at least `bgp_cardinality.ENFORCE_MIN_GAIN` times
    cheaper than the default. With eight or fewer relations Postgres otherwise
    re-plans the order from its own estimates, which are what the model
    corrects: a probe estimated at ~10 rows that returns ~1,000, a pair
    estimated at 1 that holds 1,159. Postgres still chooses the join METHODS.
    SET LOCAL: the CALLER holds the transaction it is scoped to.
    """
    if getattr(gen, "fixed_join_order", False):
        from . import planner_ext
        if (getattr(gen, "plan_advice", None) and planner_ext.RETIRED["jcl_pin"]
                and getattr(gen, "plan_source", None) != "qtree"):
            return          # the advice carries the order (planner_ext.RETIRED)
        # A qtree plan's written JOIN nesting IS the plan: always kept.
        await conn.execute("SET LOCAL join_collapse_limit = 1")


async def _apply_work_mem(conn, gen) -> None:
    """Raise `work_mem` for a statement that checks type sets by hashed
    membership (`emit_traversal.hash_type_checks`, `issues/293`).

    PostgreSQL hashes `x IN (subquery)` only when its estimate of the set fits
    `hash_mem`; otherwise it rescans the subquery for every outer row. The
    generator says how much the largest set needs (`gen.work_mem_kb`); this
    raises the session's value to it and never lowers it. SET LOCAL via
    set_config(..., true): the CALLER holds the transaction.
    """
    kb = getattr(gen, "work_mem_kb", None)
    if kb:
        await conn.execute(
            "SELECT set_config('work_mem', GREATEST("
            "pg_size_bytes(current_setting('work_mem')) / 1024, $1::bigint)::text || 'kB', true)",
            int(kb))


async def _apply_vector_scan(conn, gen) -> None:
    """Iterative HNSW scan for a statement driven by a vector top-K
    (`gen.vector_top_k`). Without it the index yields `hnsw.ef_search`
    candidates and the child-pattern filter runs on those alone, so a
    selective pattern returned fewer than K rows (`vectorization/hnsw_scan.py`).
    SET LOCAL semantics: the CALLER holds the transaction."""
    if getattr(gen, "vector_top_k", False):
        from vitalgraph.vectorization.hnsw_scan import apply_hnsw_iterative_scan_local
        await apply_hnsw_iterative_scan_local(conn)


async def _apply_planner_advice(conn, gen) -> None:
    """With advice in the statement (`planner_ext`), say what the extension
    does with an item it cannot apply: fail under `require`, warn otherwise.
    SET LOCAL, like the other read-path settings: the CALLER holds the
    transaction. No advice: nothing."""
    if getattr(gen, "plan_advice", None):
        from . import planner_ext
        await conn.execute(
            f"SET LOCAL vg_planner.on_mismatch = '{planner_ext.on_mismatch()}'")


async def _apply_read_fence(conn) -> None:
    """Set the read-path `statement_timeout` for the current transaction.

    Must be called inside a transaction: `SET LOCAL` is scoped to it, which is
    what stops the setting leaking onto a pooled connection and silently
    fencing whatever runs on it next — including a write.

    Zero means no fence. PostgreSQL spells that `statement_timeout = 0`, which
    is also what the session already inherits, so this does nothing rather than
    emitting a statement that would be a no-op.
    """
    ms = _read_statement_timeout_ms()
    if ms > 0:
        await conn.execute(f"SET LOCAL statement_timeout = '{ms}ms'")


async def _wal_insert_pos(conn) -> Optional[int]:
    """The server's WAL insert position as a byte offset, or None.

    For the write log line only: the difference between two readings is the WAL
    a write generated (ours plus anything concurrent, so an upper bound). It
    must never fail a write — a standby, for one, cannot answer it.
    """
    try:
        lsn = await conn.fetchval("SELECT pg_current_wal_insert_lsn()::text")
        hi, lo = lsn.split("/")
        return (int(hi, 16) << 32) + int(lo, 16)
    except Exception:
        return None


def _wal_mb(a: Optional[int], b: Optional[int]) -> str:
    return "?" if a is None or b is None else f"{(b - a) / 1e6:.1f}"


def classify_term(term, dt_map: Dict[str, int]) -> tuple:
    """`(term_uuid, term_text, term_type, lang, datatype_id)` for an rdflib term.

    The one classification every bulk write uses, so a caller that has to know
    a quad's uuids BEFORE writing it (the diffing upsert, issues/271) computes
    exactly the identity the write will store. `dt_map` maps datatype URI to the
    space's datatype id. A datatype missing from it hashes the literal as
    UNTYPED — the write itself resolves it first, so only a caller computing
    uuids ahead of the write sees this, and it must treat such a literal as
    unknown, not as the untyped literal it now collides with.
    """
    term_text = str(term)
    if isinstance(term, URIRef):
        term_type = 'U'
    elif isinstance(term, BNode):
        term_type = 'B'
    elif isinstance(term, Literal):
        term_type = 'L'
    else:
        term_type = 'U'
    if term_type == 'U':
        check_uri(term_text)   # issues/283

    lang = None
    datatype_id = None
    if isinstance(term, Literal):
        lang = term.language
        if term.datatype:
            datatype_id = dt_map.get(str(term.datatype))

    term_uuid = _generate_term_uuid(term_text, term_type, lang, datatype_id)
    return term_uuid, term_text, term_type, lang, datatype_id


def _generate_term_uuid(
    term_text: str, term_type: str,
    lang: Optional[str] = None, datatype_id: Optional[int] = None,
) -> uuid.UUID:
    """Deterministic UUID v5 for an RDF term.

    THE WIRE FORMAT, stated in full because it is a compatibility contract and
    the other implementation of it is being archived (`issues/241`). Every stored
    `term_uuid` in every space is this function's output, so a change here is a
    change to the identity of every term already written:

        uuid5(NAMESPACE_DNS, "\\x00".join(parts))

        parts = [term_text, term_type]
                + [f"lang:{lang}"]              iff lang is not None
                + [f"datatype:{datatype_id}"]   iff datatype_id is not None

    Four details, each of which changes the uuid if got wrong:

      * **The namespace is `uuid.NAMESPACE_DNS`** (`6ba7b810-9dad-11d1-80b4-
        00c04fd430c8`), the standard RFC 4122 constant. It is spelled as a
        literal in `_VITALGRAPH_NS` and the archived code called it "a consistent
        namespace UUID for VitalGraph terms", which reads as if it were bespoke.
        It is not. Do not "fix" it to a project-specific namespace — that
        reassigns every term uuid in every space.
      * **Absent fields are OMITTED, not empty.** A plain literal is
        `text\\x00L`, not `text\\x00L\\x00lang:\\x00datatype:`.
      * **The separator is `\\x00`**, chosen because it cannot occur in term
        text, so no value can forge a different field split.
      * **`datatype_id` is a per-space `BIGSERIAL`** (`sparql_sql_schema.py:943`),
        so the identity of a typed literal depends on a LOCAL insertion-order id.
        It agrees across spaces only because `STANDARD_DATATYPES` is seeded in
        list order at space creation — reordering that list changes every
        typed-literal uuid in every space created afterwards.
        `filter_pushdown.py:890` leans on the same invariant.

    TWO DIVERGENCES FROM THE ARCHIVED IMPLEMENTATION, so "the uuids match" is not
    a safe assumption about data written by it:

      1. This normalises `term_text` FIRST; the archived
         the archived implementation did not. A blank node
         spelled `_:b1` therefore hashes there to a different term than `b1`
         does here (`issues/065`, and `term_normalize.py` for why that is a
         wrong-answer bug rather than a cosmetic one).
      2. The archived batch write path hardcoded `datatype_id = None` for every
         term — a standing TODO, commented "doesn't have space_impl" — so typed
         literals it wrote were hashed with the datatype OMITTED and stored with
         a NULL `datatype_id`. Their uuids are not what this function produces
         for the same triple. That is the mechanism behind the datatype-loss
         family (`issues/157`, `221`, `234`) and part of why those issues end
         "existing spaces still need reloading" rather than "fixed".

    The algorithm is otherwise identical, which is what makes a space written by
    one readable by the other AT ALL — the divergences are in the INPUTS, not the
    derivation.
    """
    # Normalised first, so the two spellings of a blank node cannot hash to
    # two different terms however the caller spelled it (issues/065).
    from .term_normalize import normalize_term_text
    term_text = normalize_term_text(term_text, term_type)
    parts = [term_text, term_type]
    if lang is not None:
        parts.append(f"lang:{lang}")
    if datatype_id is not None:
        parts.append(f"datatype:{datatype_id}")
    return uuid.uuid5(_VITALGRAPH_NS, "\x00".join(parts))


def _concrete_subjects_from_update_ops(ops) -> set:
    """Return the set of concrete (URI) subject strings a SPARQL update touches.

    Covers the literal quads of INSERT/DELETE DATA, DELETE WHERE, and the
    (concrete parts of) INSERT/DELETE templates in MODIFY. Subjects that are
    variables (bound by a WHERE clause) are skipped — they can't be enumerated
    without executing, and are handled by the background edge self-heal.
    Used to keep {space}_edge in sync after execute_sparql_update.
    """
    from ..jena_sparql.jena_types import (
        URINode, UpdateDataInsert, UpdateDataDelete, UpdateModify, UpdateDeleteWhere,
    )
    subjects: set = set()
    for op in ops or []:
        if isinstance(op, (UpdateDataInsert, UpdateDataDelete, UpdateDeleteWhere)):
            quads = getattr(op, 'quads', [])
        elif isinstance(op, UpdateModify):
            quads = list(getattr(op, 'delete_quads', [])) + list(getattr(op, 'insert_quads', []))
        else:
            continue
        for q in quads:
            if isinstance(q.subject, URINode):
                subjects.add(q.subject.value)
    return subjects


def _may_change_an_edge_vitaltype(ops) -> bool:
    """Could this SPARQL update leave an edge's `edge_type_uuid` out of step
    with its vitaltype past its own transaction? (`issues/293`)

    Inside the update's transaction the edge table is kept for every CONCRETE
    subject and every named CLEAR/DROP graph (`execute_sparql_update`). What
    that cannot reach: a quad pattern whose subject is a VARIABLE (bound by a
    WHERE) with a vitaltype or variable predicate, CLEAR/DROP of DEFAULT,
    NAMED or ALL, and any operation this does not recognise (LOAD). Those
    dirty the space's marker in the update's transaction, so no query reads
    edge types off the column until a reconcile.

    INSERT DATA / DELETE DATA (every subject concrete) never dirties: the
    common SPARQL write does not contend on the marker row.
    """
    from ..jena_sparql.jena_types import (
        URINode, UpdateClear, UpdateDataInsert, UpdateDataDelete, UpdateDrop,
        UpdateModify, UpdateDeleteWhere,
    )
    vt = "http://vital.ai/ontology/vital-core#vitaltype"
    named = _cleared_graphs_from_update_ops(ops)
    for op in ops or []:
        if isinstance(op, (UpdateDataInsert, UpdateDataDelete, UpdateDeleteWhere)):
            quads = list(getattr(op, 'quads', []))
        elif isinstance(op, UpdateModify):
            quads = list(getattr(op, 'delete_quads', [])) + list(getattr(op, 'insert_quads', []))
        elif isinstance(op, (UpdateClear, UpdateDrop)):
            g = getattr(op, 'graph', None) or getattr(op, 'target', None)
            if g in named:
                continue
            return True
        else:
            return True
        for q in quads:
            if isinstance(q.subject, URINode):
                continue
            p = q.predicate
            if not isinstance(p, URINode) or p.value == vt:
                return True
    return False


def _has_where_bound_delete(ops) -> bool:
    """Does this update DELETE quads whose subject is a variable?

    Those subjects cannot be enumerated before executing, so the per-subject
    edge hooks cannot run for them. Everything else in an update is handled
    directly; this is the one case that needs a referential sweep afterwards.

    Detected rather than assumed, because the sweep costs an anti-join over the
    edge table and paying it on every update — including the overwhelmingly
    common all-concrete ones — would be a real per-write regression.
    """
    from ..jena_sparql.jena_types import (
        URINode, UpdateDataDelete, UpdateModify, UpdateDeleteWhere,
    )
    for op in ops or []:
        if isinstance(op, (UpdateDataDelete, UpdateDeleteWhere)):
            quads = getattr(op, 'quads', [])
        elif isinstance(op, UpdateModify):
            quads = list(getattr(op, 'delete_quads', []))
        else:
            continue
        for q in quads:
            if not isinstance(q.subject, URINode):
                return True
    return False


def _concrete_predicates_from_update_ops(ops) -> set:
    """Predicate URIs an update inserts or deletes with, where concrete.

    A SPARQL update usually binds its subject and object but names the predicate
    literally — `DELETE WHERE { ?s <p> ?o }`. So even when the affected quads
    cannot be enumerated, the set of predicates whose counts moved is known, and
    recomputing those is bounded by one predicate's rows.

    Used to keep rdf_stats true after execute_sparql_update, which otherwise
    maintains no stats at all (issues/068).
    """
    from ..jena_sparql.jena_types import (
        URINode, UpdateDataInsert, UpdateDataDelete, UpdateModify,
        UpdateDeleteWhere,
    )
    preds: set = set()
    for op in ops or []:
        if isinstance(op, (UpdateDataInsert, UpdateDataDelete, UpdateDeleteWhere)):
            quads = getattr(op, 'quads', [])
        elif isinstance(op, UpdateModify):
            quads = (list(getattr(op, 'delete_quads', []))
                     + list(getattr(op, 'insert_quads', [])))
        else:
            continue
        for q in quads:
            if isinstance(q.predicate, URINode):
                preds.add(q.predicate.value)
    return preds


def _cleared_graphs_from_update_ops(ops) -> set:
    """Graph URIs a SPARQL update empties via CLEAR or DROP.

    These forms name no subjects, so `_concrete_subjects_from_update_ops`
    returns nothing for them and the per-subject edge hooks never run — leaving
    every edge row of the dropped graph orphaned while its quads are gone
    (issues/064).

    Only a NAMED graph is returned. `CLEAR ALL` / `CLEAR DEFAULT` are
    deliberately not handled here: they are not scoped to one context, and
    guessing a context to delete by would be worse than leaving it to the
    background orphan cleanup, which is bounded and correct for any shape.
    """
    from ..jena_sparql.jena_types import UpdateClear, UpdateDrop
    graphs: set = set()
    for op in ops or []:
        if not isinstance(op, (UpdateClear, UpdateDrop)):
            continue
        g = getattr(op, 'graph', None)
        if g:
            graphs.add(g)
        else:
            target = (getattr(op, 'target', '') or '')
            # A target that is itself a URI rather than DEFAULT/NAMED/ALL.
            if target and target not in ("DEFAULT", "NAMED", "ALL"):
                graphs.add(target)
    return graphs


class _SparqlSQLGraphsAdapter:
    """Lightweight adapter so endpoint code can call ``db_space_impl.graphs.list_graphs()``
    and ``db_space_impl.graphs.get_graph()``, the shape inherited from the
    archived hybrid backend."""

    def __init__(self, space_impl: 'SparqlSQLSpaceImpl'):
        self._impl = space_impl

    async def list_graphs(self, space_id: str) -> List[Dict[str, Any]]:
        rows = await self._impl.list_graphs(space_id)

        # A space with exactly ONE graph can take the catalog estimate: every
        # quad in the table belongs to that graph, so the table-level
        # `reltuples` IS the graph's count. 1.7 ms against 4,591 ms, and exact
        # or near-exact on every quad table measured here.
        #
        # This is only sound because of the "exactly one" test. With two graphs
        # the table total says nothing about either of them, and there is no
        # per-context estimate in the catalog — those keep the cached exact
        # count.
        #
        # The estimate is used for DISPLAY. `list_graphs` and `get_graph` are
        # its only callers and both feed the UI; nothing verifies a load against
        # it. If that changes, the caller should ask for the exact count.
        single_graph_estimate = None
        if len(rows) == 1:
            single_graph_estimate = await self._impl.get_rdf_quad_count_estimate(space_id)

        # Normalise to the dict shape the endpoint expects
        graphs = []
        for r in rows:
            graph_uri = r.get('graph_uri')
            triple_count = 0
            if graph_uri:
                if single_graph_estimate is not None:
                    triple_count = single_graph_estimate
                else:
                    try:
                        triple_count = await self._impl.get_rdf_quad_count(space_id, graph_uri)
                    except Exception:
                        pass
            graphs.append({
                'graph_uri': graph_uri,
                'graph_name': r.get('graph_name'),
                'triple_count': triple_count,
                'created_time': r.get('created_time'),
                'updated_time': None,
            })
        return graphs

    async def get_graph(self, space_id: str, graph_uri: str) -> Optional[Dict[str, Any]]:
        rows = await self._impl._db.execute_query(
            "SELECT graph_uri, graph_name, created_time FROM graph "
            "WHERE space_id = $1 AND graph_uri = $2",
            [space_id, graph_uri],
        )
        if not rows:
            return None
        r = rows[0]
        triple_count = 0
        try:
            triple_count = await self._impl.get_rdf_quad_count(space_id, graph_uri)
        except Exception:
            pass
        return {
            'graph_uri': r.get('graph_uri'),
            'graph_name': r.get('graph_name'),
            'triple_count': triple_count,
            'created_time': r.get('created_time'),
            'updated_time': None,
        }

    async def create_graph(self, space_id: str, graph_uri: str,
                           graph_name: Optional[str] = None) -> bool:
        return await self._impl.create_graph(space_id, graph_uri, graph_name)

    async def drop_graph(self, space_id: str, graph_uri: str) -> bool:
        return await self._impl.drop_graph(space_id, graph_uri)

    async def clear_graph(self, space_id: str, graph_uri: str) -> bool:
        """Clear all quads for a graph but keep the graph record."""
        try:
            t = self._impl.schema.get_table_names(space_id)
            async with self._impl._db._pool.acquire() as conn:
                ctx_uuid = await conn.fetchval(
                    f"SELECT term_uuid FROM {t['term']} "
                    f"WHERE term_text = $1 AND term_type = 'U'",
                    graph_uri,
                )
                if ctx_uuid:
                    # The graph's edge rows go WITH its quads, in one
                    # transaction (`issues/293`). Left behind they are orphans
                    # every edge walk joins, and where edge types are read off
                    # the edge table they pass the type check as well.
                    from .sync_edge_table import delete_edges_for_context
                    async with conn.transaction():
                        await conn.execute(
                            f"DELETE FROM {t['rdf_quad']} WHERE context_uuid = $1",
                            ctx_uuid,
                        )
                        await delete_edges_for_context(conn, space_id, ctx_uuid)
                        # Its segmentation job rows go too.
                        from ...document.segmentation_job_manager import (
                            delete_jobs_for_graph)
                        await delete_jobs_for_graph(conn, space_id, graph_uri)
            # Invalidate entity graph + count cache (local, synchronous)
            try:
                from ...cache.entity_graph_cache import _entity_graph_cache
                from ...cache.count_cache import _count_cache
                _entity_graph_cache.invalidate_graph(space_id, graph_uri)
                _count_cache.invalidate_graph(space_id, graph_uri)
            except Exception:
                pass
            # Notify other instances of graph clear
            try:
                sm = self._impl._signal_manager or (
                    self._impl.db_impl.get_signal_manager() if self._impl.db_impl else None)
                if sm:
                    from vitalgraph.signal.signal_manager import SIGNAL_TYPE_UPDATED
                    await sm.notify_graphs_changed(SIGNAL_TYPE_UPDATED)
                    await sm.notify_graph_changed(graph_uri, SIGNAL_TYPE_UPDATED, space_id=space_id)
            except Exception as ne:
                logger.debug("Graph clear notify failed (non-critical): %s", ne)
            return True
        except Exception as e:
            logger.error("clear_graph(%s, %s) failed: %s", space_id, graph_uri, e)
            return False


class _SparqlSQLTransaction:
    """Async context-manager transaction wrapper for the sparql_sql backend.

    Mirrors the archived backend's transaction object so that ``execute_with_transaction``
    in impl_utils.py works identically for both backends.
    """

    def __init__(self, connection, transaction, pool):
        self.connection = connection
        self.transaction = transaction
        self.pool = pool
        self._committed = False
        self._rolled_back = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None and not self._committed and not self._rolled_back:
            await self.commit()
        elif not self._rolled_back:
            await self.rollback()
        await self.pool.release(self.connection)

    async def commit(self):
        if not self._committed and not self._rolled_back:
            await self.transaction.commit()
            self._committed = True

    async def rollback(self):
        if not self._committed and not self._rolled_back:
            await self.transaction.rollback()
            self._rolled_back = True

    def get_connection(self):
        return self.connection


class _SparqlSQLCoreAdapter:
    """Provides ``create_transaction()`` so endpoint impl_utils can open
    transactions on this backend.

    THE CONTRACT the callers rely on, recorded here because the implementation it
    was written against is being archived (`issues/241`): acquire a connection
    from the pool, start a transaction on it, and hand back an object carrying
    ``(connection, transaction, pool)`` that commits or rolls back once and
    releases the connection on the way out. ``space_impl`` is accepted and
    ignored — the archived signature took it, and callers still pass it.

    TWO THINGS THE ARCHIVED VERSION DID THAT THIS DID NOT — BOTH FIXED
    2026-10-11 (`issues/231`). Recorded as they were, because the gap is what a
    test pins:

      * **It called ``track_connection()``** (`utils/resource_manager.py:212`) on
        the acquired connection. That helper is still live and this backend uses
        it in `sparql_sql_db_impl.py` — just not on this path, so a transaction
        opened here is invisible to whatever that tracking is for.
      * **It released the connection if starting the transaction raised.** Here,
        if ``tr.start()`` fails after ``acquire()`` succeeded, the connection is
        never released — it leaks for the life of the process. On a 30-connection
        pool with no bulkhead that is 1/30th of the box per occurrence, and
        `issues/229` is what pool exhaustion looks like from the outside: fewer
        results, HTTP 200, no error.
    """

    def __init__(self, space_impl: 'SparqlSQLSpaceImpl'):
        self._impl = space_impl

    async def create_transaction(self, space_impl=None) -> _SparqlSQLTransaction:
        # FIXED 2026-10-11 (`issues/231`): both gaps the docstring records.
        # Deferred until the QUERY/MUTATION pool split, which production then
        # showed no case for (one pool wait over 1 s in 10 days, on the
        # internal pool), so it lands on its own, modelled on
        # `SparqlSQLDbImpl.create_transaction`.
        pool = self._impl._db._pool
        conn = await pool.acquire()
        try:
            from ...utils.resource_manager import track_connection
            track_connection(conn)
            tr = conn.transaction()
            await tr.start()
        except BaseException:
            # A failed start must not keep the connection: it would be gone for
            # the life of the process, silently (`issues/229`'s symptom).
            await pool.release(conn)
            raise
        return _SparqlSQLTransaction(conn, tr, pool)


class _SparqlSQLDbOpsAdapter:
    """A transaction-aware quad-operations layer reached as
    ``db_space_impl.db_ops`` — delegates to methods already on
    ``SparqlSQLSpaceImpl`` so that ``ObjectsImpl`` (and friends) can call
    ``db_space_impl.db_ops.add_rdf_quads_batch()`` etc.

    The shape is inherited from the archived hybrid backend's db-ops layer
    (`issues/241`), which existed for the same reason — callers want quad ops that
    take an optional caller transaction, and the space impl's own methods are the
    implementation. Named here rather than by reference to the archived class, so
    the reason this indirection exists survives the archive."""

    def __init__(self, space_impl: 'SparqlSQLSpaceImpl'):
        self._impl = space_impl

    async def add_rdf_quads_batch(self, space_id: str, quads: list,
                                  transaction=None, auto_commit: bool = True) -> int:
        if not quads:
            return 0
        conn = transaction.get_connection() if transaction else None
        return await self._impl.add_rdf_quads_batch(
            space_id, quads, connection=conn)

    async def remove_rdf_quads_batch(self, space_id: str, quads: list,
                                     transaction=None, auto_commit: bool = True) -> int:
        if not quads:
            return 0
        # Pass the caller's connection through, as add_rdf_quads_batch does.
        # Dropping it committed the delete outside the caller's transaction
        # (`issues/357`).
        conn = transaction.get_connection() if transaction else None
        return await self._impl.remove_rdf_quads_batch(
            space_id, quads, connection=conn)

    async def precommit_terms(self, space_id: str, quads: list) -> int:
        """Commit these quads' terms before the write's own transaction opens
        (`issues/358`). Call it OUTSIDE the caller's transaction."""
        if not quads:
            return 0
        return await self._impl.precommit_terms(space_id, quads)

    async def add_rdf_quads_batch_bulk(self, space_id: str, quads: list,
                                      connection=None) -> int:
        if not quads:
            return 0
        return await self._impl.add_rdf_quads_batch_bulk(
            space_id, quads, connection=connection)

    async def prefetch_write(self, space_id: str, quads: list):
        """Warm the pages a write of `quads` will touch (`write_prefetch.py`).
        Call it BEFORE opening the write's transaction or taking its locks."""
        return await self._impl.prefetch_write(space_id, quads)

    async def remove_rdf_quads_batch_bulk(self, space_id: str, quads: list,
                                          connection=None) -> int:
        if not quads:
            return 0
        return await self._impl.remove_rdf_quads_batch_bulk(
            space_id, quads, connection=connection)

    async def remove_quads_by_subject_uris(self, space_id: str,
                                           subject_uris: list,
                                           graph_id: Optional[str] = None,
                                           transaction=None) -> int:
        """Remove all quads for the given subject URIs."""
        if not subject_uris:
            return 0
        if graph_id is None:
            graph_id = "main"
        t = self._impl.schema.get_table_names(space_id)
        removed = 0
        async with self._impl._db._pool.acquire() as conn:
            # An edge subject's row in the edge table goes with its quads, in
            # one transaction (`issues/293`): left behind it is an orphan every
            # edge walk joins, and passes an edge-type check read off the table.
            from .sync_edge_table import sync_edge_table_before_delete
            s_uuids = [_generate_term_uuid(uri, 'U') for uri in subject_uris]
            async with conn.transaction():
                await sync_edge_table_before_delete(conn, space_id, s_uuids)
                for s_uuid in s_uuids:
                    result = await conn.execute(
                        f"DELETE FROM {t['rdf_quad']} WHERE subject_uuid = $1",
                        s_uuid,
                    )
                    if 'DELETE' in result:
                        removed += 1
        return removed


class SparqlSQLSpaceImpl(SpaceBackendInterface, SparqlBackendInterface):
    """
    PostgreSQL-only space backend powered by the V2 SPARQL-to-SQL pipeline.

    Lifecycle:
        impl = SparqlSQLSpaceImpl(postgresql_config, sidecar_config)
        await impl.connect()
        ...
        await impl.disconnect()
    """

    def __init__(
        self,
        postgresql_config: dict,
        sidecar_config: Optional[dict] = None,
    ):
        self.postgresql_config = postgresql_config
        self.sidecar_config = sidecar_config or {}
        self.sidecar_url: str = self.sidecar_config.get(
            'url', 'http://localhost:7070'
        )
        self.schema = SparqlSQLSchema()

        # Owned components (created on connect)
        self.db_impl: Optional[SparqlSQLDbImpl] = None
        self.connected = False
        self._signal_manager = None

        # Database objects layer (inherited API shape)
        self.db_objects = SparqlSQLDbObjects(self)

        # Graph management adapter (inherited API shape)
        self.graphs = _SparqlSQLGraphsAdapter(self)

        # Database operations adapter (inherited API shape)
        self.db_ops = _SparqlSQLDbOpsAdapter(self)

        # Core adapter (provides create_transaction)
        self.core = _SparqlSQLCoreAdapter(self)

        # Shared async HTTP client for sidecar (created lazily)
        self._sidecar_client = None

        logger.info("SparqlSQLSpaceImpl initialized (sidecar=%s)", self.sidecar_url)

    @property
    def _db(self) -> SparqlSQLDbImpl:
        """Return db_impl, raising if not connected."""
        if self.db_impl is None:
            raise RuntimeError("SparqlSQLSpaceImpl not connected — call connect() first")
        return self.db_impl

    # ==================================================================
    # Connection lifecycle
    # ==================================================================

    async def connect(self) -> bool:
        """Create asyncpg pool, configure db_provider, verify admin tables."""
        try:
            self.db_impl = SparqlSQLDbImpl(self.postgresql_config)
            ok = await self.db_impl.connect()
            if not ok:
                return False

            # Configure the V2 pipeline's db_provider with our pool
            if not db_provider.is_configured():
                db_provider.configure(self.db_impl)

            self.connected = True
            logger.info("SparqlSQLSpaceImpl connected")
            return True

        except Exception as e:
            logger.error("SparqlSQLSpaceImpl connect failed: %s", e)
            return False

    async def disconnect(self) -> bool:
        """Shut down the asyncpg pool and sidecar client."""
        try:
            if self._sidecar_client:
                await self._sidecar_client.close()
                self._sidecar_client = None
            if self.db_impl:
                await self.db_impl.disconnect()
            self.connected = False
            logger.info("SparqlSQLSpaceImpl disconnected")
            return True
        except Exception as e:
            logger.error("SparqlSQLSpaceImpl disconnect error: %s", e)
            return False

    def close(self) -> None:
        """Synchronous close (for shutdown hooks)."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self.disconnect())
            else:
                loop.run_until_complete(self.disconnect())
        except Exception:
            pass

    def _get_sidecar_client(self):
        """Return a shared AsyncSidecarClient, creating it lazily on first use."""
        if self._sidecar_client is None:
            from ..jena_sparql.jena_sidecar_client import AsyncSidecarClient
            self._sidecar_client = AsyncSidecarClient(base_url=self.sidecar_url)
        return self._sidecar_client

    @asynccontextmanager
    async def get_db_connection(self):
        """Yield an asyncpg connection from the pool."""
        if not self.connected or not self.db_impl or not self.db_impl.connection_pool:
            raise RuntimeError("SparqlSQLSpaceImpl not connected")
        async with self._db._pool.acquire() as conn:
            yield conn

    # ==================================================================
    # Space lifecycle
    # ==================================================================

    async def create_space_storage(self, space_id: str,
                                   partition_quads: int = 0) -> bool:
        """Create the space's objects, named under a newly allocated key.

        The key is registered in this process BEFORE any DDL, because every
        name the schema generates comes from `space_prefix`. The row that
        records the key is written afterwards by `create_space_metadata`.
        """
        from .space_names import (begin_create, end_create, forget_storage_key,
                                  registered_storage_key)
        from .space_storage_key import allocate_storage_key
        own_key = None
        try:
            async with self._db._pool.acquire() as conn:
                # Held until `create_space_metadata` writes or abandons the row:
                # a NOTICE of another instance's same-id create must not swap
                # this create's key out from under it (`issues/348`).
                own_key = await allocate_storage_key(conn)
                begin_create(space_id, own_key)
                await SparqlSQLSchema.create_space(conn, space_id, partition_quads)
            return True
        except Exception as e:
            logger.error("create_space_storage(%s) failed: %s", space_id, e)
            if own_key is not None and registered_storage_key(space_id) == own_key:
                await self._drop_partial_create(space_id, own_key)
                forget_storage_key(space_id)
            elif own_key is not None:
                # Not reachable with the per-id create lock, but if the map has
                # lost this create's key, dropping by `space_prefix` would name
                # some other space's objects. Leave them, and say so.
                logger.warning(
                    "create_space_storage(%s) failed after allocating key %s, "
                    "and the key map no longer holds it (it holds %s); its "
                    "partial objects (vgs_%s_*) are left as orphans",
                    space_id, own_key, registered_storage_key(space_id), own_key)
            end_create(space_id)
            return False

    async def _drop_partial_create(self, space_id: str, own_key: str) -> None:
        """Drop what a failed create built before it failed.

        Its objects are named under its own key, which nothing else knows: no
        `space` row records it, and the key is forgotten next. Left behind they
        are orphans that only `scripts/cleanup_orphan_space_tables.py` finds
        (`issues/348`). Dropped while the key is still held, so `space_prefix`
        names THESE objects and no other space's. A fresh connection: the
        failure may have been the one the create was using.
        """
        try:
            async with self._db._pool.acquire() as conn:
                await SparqlSQLSchema.drop_space(conn, space_id)
        except Exception as e:
            logger.error(
                "create_space_storage(%s) failed, and dropping its partial "
                "objects (vgs_%s_*) failed too; they are orphans: %s",
                space_id, own_key, e)

    # Attempts for a space drop that loses on lock contention (issues/342).
    DROP_ATTEMPTS = 3
    DROP_RETRY_BASE_SECONDS = 2.0

    async def delete_space_storage(self, space_id: str) -> bool:
        """Drop every table of a space and its `graph` / `space` rows, ATOMICALLY.

        It is one transaction because the drop is dozens of statements. Run
        without one, a lock timeout partway (startup work held locks on the
        space) left a half-dropped space behind: the `space` row and 14 tables,
        21 GB, which the manager then reported as deleted (`issues/342`).
        Rolled back now, a failure leaves the space whole.

        Lock contention (`55P03` lock_timeout, `40P01` deadlock) is retried: the
        usual holder is startup, maintenance or a query on the same space, and it
        finishes. Everything else fails at once.

        Returns False only on a real failure. A space whose tables are already
        gone still drops cleanly (every DROP is IF EXISTS), so False never means
        "nothing to delete".
        """
        import asyncpg
        for attempt in range(1, self.DROP_ATTEMPTS + 1):
            try:
                async with self._db._pool.acquire() as conn:
                    async with conn.transaction():
                        await SparqlSQLSchema.drop_space(conn, space_id)
                        await conn.execute(
                            "DELETE FROM graph WHERE space_id = $1", space_id)
                        await conn.execute(
                            "DELETE FROM space WHERE space_id = $1", space_id)
                from .space_names import forget_storage_key
                forget_storage_key(space_id)
                return True
            except (asyncpg.LockNotAvailableError,
                    asyncpg.DeadlockDetectedError) as e:
                if attempt == self.DROP_ATTEMPTS:
                    logger.error(
                        "delete_space_storage(%s) failed: lock contention on "
                        "%d attempts, last: %s. Rolled back; the space is intact.",
                        space_id, attempt, e)
                    return False
                delay = self.DROP_RETRY_BASE_SECONDS * attempt
                logger.warning(
                    "delete_space_storage(%s): %s (attempt %d/%d); rolled back, "
                    "retrying in %.0fs", space_id, e, attempt,
                    self.DROP_ATTEMPTS, delay)
                await asyncio.sleep(delay)
            except Exception as e:
                logger.error(
                    "delete_space_storage(%s) failed: %s. Rolled back; the space "
                    "is intact.", space_id, e)
                return False
        return False

    async def space_exists(self, space_id: str) -> bool:
        try:
            async with self._db._pool.acquire() as conn:
                return await SparqlSQLSchema.space_tables_exist(conn, space_id)
        except Exception as e:
            logger.error("space_exists(%s) failed: %s", space_id, e)
            return False

    async def get_space_metadata(self, space_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single space row from the space table, or None if not found.

        Also brings the space's storage key into this process's key map, since
        a space loaded here may have been created or re-keyed elsewhere.
        """
        try:
            rows = await self._db.execute_query(
                "SELECT space_id, space_name, space_description, tenant, update_time "
                "FROM space WHERE space_id = $1",
                [space_id],
            )
            if rows:
                from .space_storage_key import load_storage_keys
                async with self._db._pool.acquire() as conn:
                    await load_storage_keys(conn, space_id)
            return rows[0] if rows else None
        except Exception as e:
            logger.error("get_space_metadata(%s) failed: %s", space_id, e)
            return None

    async def list_spaces(self) -> List[Dict[str, Any]]:
        """List all spaces from PostgreSQL admin tables."""
        try:
            results = await self._db.execute_query(
                "SELECT * FROM space ORDER BY space_id"
            )
            # Every caller that lists spaces is about to name their objects.
            from .space_storage_key import load_storage_keys
            async with self._db._pool.acquire() as conn:
                await load_storage_keys(conn)
            return results
        except Exception as e:
            logger.error("list_spaces failed: %s", e)
            return []

    async def get_space_info(self, space_id: str) -> Dict[str, Any]:
        try:
            t = self.schema.get_table_names(space_id)

            # Both are WHOLE-TABLE counts, which is exactly what the catalog
            # estimate answers. Measured on `sp_lead_synth_100k`: these two
            # exact counts were 3,624-4,397 ms on EVERY call — the space page
            # loading in ~15 s each time — against 50.5M quads and 10.4M terms.
            # `reltuples` was exact for six of eight quad tables here and 0.635%
            # out on the worst, which a space-info panel does not care about.
            #
            # Not cached, deliberately: a catalog read is already cheap, and
            # caching an estimate stacks staleness on staleness.
            quad_count = await self._table_row_estimate(t['rdf_quad'])
            term_count = await self._table_row_estimate(t['term'])
            estimated = quad_count is not None and term_count is not None

            # Fall back to exact only when the catalog has no usable number —
            # a table that has never been analysed reports -1 (PG14+).
            if quad_count is None or term_count is None:
                async with self._db._pool.acquire() as conn:
                    if quad_count is None:
                        quad_count = await conn.fetchval(
                            f"SELECT COUNT(*) FROM {t['rdf_quad']}")
                    if term_count is None:
                        term_count = await conn.fetchval(
                            f"SELECT COUNT(*) FROM {t['term']}")
            # Graph records
            graph_rows = await self._db.execute_query(
                "SELECT graph_uri, graph_name FROM graph WHERE space_id = $1",
                [space_id],
            )
            return {
                'space_id': space_id,
                'backend_type': 'sparql_sql',
                'quad_count': quad_count,
                'term_count': term_count,
                'counts_estimated': estimated,
                'graphs': graph_rows,
            }
        except Exception as e:
            logger.error("get_space_info(%s) failed: %s", space_id, e)
            return {'space_id': space_id, 'error': str(e)}

    # ==================================================================
    # Space metadata
    # ==================================================================

    async def create_space_metadata(self, space_id: str, metadata: Dict[str, Any]) -> bool:
        from .space_names import end_create, registered_storage_key
        try:
            from .space_storage_key import allocate_storage_key
            # The key this create's objects were made under. `begin_create`
            # holds it in the map, so a NOTICE of another instance's same-id
            # create cannot have replaced it (`issues/348`).
            own_key = registered_storage_key(space_id)
            async with self._db._pool.acquire() as conn:
                # The row records the key the objects were created under.
                #
                # An existing row is overwritten ONLY when it names no objects:
                # its key's quad table and its id's quad table are both absent
                # (a row left without tables), or it already holds this key.
                # Creation checks for the space first, but another instance can
                # create the same id between that check and this write; an
                # unguarded upsert then re-pointed that space's row at this
                # create's empty tables and cut its data off (`issues/348`).
                written = await conn.fetchval(
                    """INSERT INTO space (space_id, space_name, space_description, tenant,
                                          update_time, storage_key)
                       VALUES ($1, $2, $3, $4, NOW(), $5)
                       ON CONFLICT (space_id) DO UPDATE SET
                           space_name = EXCLUDED.space_name,
                           space_description = EXCLUDED.space_description,
                           tenant = EXCLUDED.tenant,
                           update_time = NOW(),
                           storage_key = EXCLUDED.storage_key
                       WHERE space.storage_key IS NOT DISTINCT FROM EXCLUDED.storage_key
                          OR (to_regclass('public.' || quote_ident(
                                  'vgs_' || space.storage_key || '_rdf_quad')) IS NULL
                              AND to_regclass('public.' || quote_ident(
                                  space.space_id || '_rdf_quad')) IS NULL)
                       RETURNING space_id""",
                    space_id,
                    metadata.get('space_name', space_id),
                    metadata.get('space_description', ''),
                    metadata.get('tenant', 'default'),
                    # The key the objects were just created under; a fresh one
                    # only for a row written without storage (none today).
                    own_key or await allocate_storage_key(conn),
                )
                if written is None:
                    await self._abandon_lost_create(conn, space_id)
                    from vitalgraph.space.space_manager import SpaceAlreadyExistsError
                    raise SpaceAlreadyExistsError(
                        f"Space '{space_id}' already exists (created concurrently "
                        f"elsewhere)")
                # A new space's edge types are maintained from its first write
                # (`sync_edge_table`, `issues/293`). Only while its edge table
                # is still EMPTY: a row written over existing objects marks
                # nothing, and those are left to the migration.
                from .sync_edge_table import mark_new_space_edge_types
                try:
                    empty = await conn.fetchval(
                        f"SELECT NOT EXISTS (SELECT 1 FROM {space_prefix(space_id)}_edge)")
                except Exception:
                    empty = False
                if empty:
                    await mark_new_space_edge_types(conn, space_id)
            return True
        except Exception as e:
            from vitalgraph.space.space_manager import SpaceAlreadyExistsError
            if isinstance(e, SpaceAlreadyExistsError):
                raise
            logger.error("create_space_metadata(%s) failed: %s", space_id, e)
            return False
        finally:
            end_create(space_id)

    async def _abandon_lost_create(self, conn, space_id: str) -> None:
        """Undo a create that lost its row to an existing space of the same id.

        Drops ONLY this create's objects — they are named under the key it
        allocated, which `begin_create` still holds as the one `space_prefix`
        gives — and only then releases the hold and loads the existing row's
        key, so this process names the space as it is. Never
        `delete_space_storage`: that also deletes the `space` and `graph` rows
        by id, which are the OTHER space's.
        """
        from .space_names import end_create
        from .space_storage_key import load_storage_keys
        try:
            await SparqlSQLSchema.drop_space(conn, space_id)
        except Exception as e:
            logger.error(
                "create of %s lost to an existing space; dropping its own "
                "objects (%s) failed, they are orphans: %s",
                space_id, space_prefix(space_id), e)
        end_create(space_id)
        # A failed reload must not escape. Any error but SpaceAlreadyExistsError
        # makes `create_space_metadata` return False, and `SpaceImpl.create`'s
        # rollback then runs `delete_space_storage`, which deletes the `space`
        # and `graph` rows BY ID — the winning space's. On failure the dropped
        # key is forgotten instead, so the next request re-reads the row.
        try:
            await load_storage_keys(conn, space_id)
        except Exception as e:
            from .space_names import forget_storage_key
            forget_storage_key(space_id)
            logger.error(
                "create of %s lost to an existing space; loading that space's "
                "key failed, it will be re-read on next use: %s", space_id, e)

    async def update_space_metadata(self, space_id: str, metadata: Dict[str, Any]) -> bool:
        """Update space_name and/or space_description in the space table."""
        try:
            sets = []
            params = []
            idx = 1

            if 'space_name' in metadata:
                sets.append(f"space_name = ${idx}")
                params.append(metadata['space_name'])
                idx += 1
            if 'space_description' in metadata:
                sets.append(f"space_description = ${idx}")
                params.append(metadata['space_description'])
                idx += 1

            if not sets:
                return True  # nothing to update

            sets.append(f"update_time = NOW()")
            params.append(space_id)

            sql = f"UPDATE space SET {', '.join(sets)} WHERE space_id = ${idx}"
            await self._db.execute_query(sql, params)
            return True
        except Exception as e:
            logger.error("update_space_metadata(%s) failed: %s", space_id, e)
            return False

    # ==================================================================
    # Graph auto-registration. THE RULE, stated here because the backend it was
    # copied from (`DualWriteCoordinator`) is being archived (`issues/241`):
    # inserting a quad into a graph URI implicitly creates that graph's catalog
    # row. Callers depend on never having to create a graph first, and
    # `issues/116` is what happens when only SOME write paths honour it —
    # quads in a graph the `graph` table has never heard of.
    # ==================================================================

    def _extract_graph_uris_from_quads(
        self, quads: List[Tuple[Any, ...]],
    ) -> List[str]:
        """Extract unique graph URIs from quad tuples, excluding 'default'."""
        graph_uris: set = set()
        for quad in quads:
            if len(quad) >= 4:
                g = quad[3]
                g_str = str(g) if g else None
                if g_str and g_str != 'default':
                    graph_uris.add(g_str)
        return list(graph_uris)

    async def _ensure_graphs_registered(
        self, space_id: str, quads: list, connection=None,
    ) -> None:
        """Auto-register every graph URI found in *quads* that is not yet
        in the ``graph`` table — inserting data into a graph URI implicitly
        creates the graph record. Inherited behaviour, now this backend's own
        contract rather than a replication of the archived one.

        ON THE CALLER'S CONNECTION WHEN IT HAS ONE (`issues/274`). This used to
        go through the request pool even when the caller was holding a pooled
        connection for its write transaction: a nested acquisition. With a
        request pool of N and N concurrent writers, every one of them waited
        the acquire timeout (15 s) and then wrote without registering, behind a
        WARNING — reproduced with a one-connection pool, where every upsert took
        16-19 s against ~1 s. Inside the caller's transaction the registration
        also rolls back with the write, and a failure fails the write instead of
        leaving data in an uncatalogued graph.

        ONE statement for the batch's graphs, not a read of every graph in the
        space followed by an insert per missing one. No per-process cache of
        registered graphs: a graph can be deleted by another process (the admin
        command, another task), and a stale cache would write into it without a
        catalog row.
        """
        graph_uris = self._extract_graph_uris_from_quads(quads)
        # The context backing the DEFAULT graph is storage, not a graph a user
        # created, so it never earns a catalog row (`named_graph_semantics`
        # §4.2). The same carve-out is in `register_graphs_from_data`; this is
        # the write path, and missing it here is why `urn:default` still
        # appeared in listings after that one was fixed.
        graph_uris = [g for g in graph_uris if not is_default_graph(g)]
        if not graph_uris:
            return
        names = [uri.rsplit('/', 1)[-1] for uri in graph_uris]
        sql = ("INSERT INTO graph (space_id, graph_uri, graph_name, created_time) "
               "SELECT $1, u.uri, u.name, $4 "
               "FROM unnest($2::text[], $3::text[]) AS u(uri, name) "
               "ON CONFLICT (space_id, graph_uri) DO NOTHING")
        args = (space_id, list(graph_uris), names, datetime.now())
        if connection is not None:
            await connection.execute(sql, *args)
            return
        try:
            async with self._db._pool.acquire() as conn:
                await conn.execute(sql, *args)
        except Exception as e:
            logger.warning("_ensure_graphs_registered(%s) failed: %s", space_id, e)

    # ==================================================================
    # Graph management
    # ==================================================================

    async def create_graph(self, space_id: str, graph_uri: str,
                           graph_name: Optional[str] = None) -> bool:
        try:
            if graph_name is None:
                graph_name = graph_uri.rsplit('/', 1)[-1]
            await self._db.execute_query(
                """INSERT INTO graph (space_id, graph_uri, graph_name, created_time)
                   VALUES ($1, $2, $3, $4)""",
                [space_id, graph_uri, graph_name, datetime.now()],
            )
            # Notify other instances of graph creation
            try:
                sm = self._signal_manager or (self.db_impl.get_signal_manager() if self.db_impl else None)
                if sm:
                    from vitalgraph.signal.signal_manager import SIGNAL_TYPE_CREATED
                    await sm.notify_graphs_changed(SIGNAL_TYPE_CREATED)
                    await sm.notify_graph_changed(graph_uri, SIGNAL_TYPE_CREATED, space_id=space_id)
            except Exception as ne:
                logger.debug("Graph creation notify failed (non-critical): %s", ne)
            return True
        except Exception as e:
            logger.error("create_graph(%s, %s) failed: %s", space_id, graph_uri, e)
            return False

    async def drop_graph(self, space_id: str, graph_uri: str) -> bool:
        try:
            # Remove quads for this graph
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                ctx_uuid = await conn.fetchval(
                    f"SELECT term_uuid FROM {t['term']} "
                    f"WHERE term_text = $1 AND term_type = 'U'",
                    graph_uri,
                )
                if ctx_uuid:
                    # The graph's edge rows go WITH its quads, in one
                    # transaction (`issues/293`). Left behind they are orphans
                    # every edge walk joins, and where edge types are read off
                    # the edge table they pass the type check as well.
                    from .sync_edge_table import delete_edges_for_context
                    async with conn.transaction():
                        await conn.execute(
                            f"DELETE FROM {t['rdf_quad']} WHERE context_uuid = $1",
                            ctx_uuid,
                        )
                        await delete_edges_for_context(conn, space_id, ctx_uuid)
                        # Its segmentation job rows go too.
                        from ...document.segmentation_job_manager import (
                            delete_jobs_for_graph)
                        await delete_jobs_for_graph(conn, space_id, graph_uri)
            # Remove graph record
            await self._db.execute_query(
                "DELETE FROM graph WHERE space_id = $1 AND graph_uri = $2",
                [space_id, graph_uri],
            )
            # Invalidate entity graph + count cache (local, synchronous)
            try:
                from ...cache.entity_graph_cache import _entity_graph_cache
                from ...cache.count_cache import _count_cache
                _entity_graph_cache.invalidate_graph(space_id, graph_uri)
                _count_cache.invalidate_graph(space_id, graph_uri)
            except Exception:
                pass
            # Notify other instances of graph deletion
            try:
                sm = self._signal_manager or (self.db_impl.get_signal_manager() if self.db_impl else None)
                if sm:
                    from vitalgraph.signal.signal_manager import SIGNAL_TYPE_DELETED
                    await sm.notify_graphs_changed(SIGNAL_TYPE_DELETED)
                    await sm.notify_graph_changed(graph_uri, SIGNAL_TYPE_DELETED, space_id=space_id)
            except Exception as ne:
                logger.debug("Graph deletion notify failed (non-critical): %s", ne)
            return True
        except Exception as e:
            logger.error("drop_graph(%s, %s) failed: %s", space_id, graph_uri, e)
            return False

    async def list_graphs(self, space_id: str) -> List[Dict[str, Any]]:
        try:
            return await self._db.execute_query(
                "SELECT graph_uri, graph_name, created_time FROM graph "
                "WHERE space_id = $1 ORDER BY graph_uri",
                [space_id],
            )
        except Exception as e:
            logger.error("list_graphs(%s) failed: %s", space_id, e)
            return []

    # ==================================================================
    # Term management
    # ==================================================================

    async def add_term(self, space_id: str, term_text: str, term_type: str,
                       lang: Optional[str] = None,
                       datatype_id: Optional[int] = None) -> Optional[str]:
        try:
            term_uuid = _generate_term_uuid(term_text, term_type, lang, datatype_id)
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                await conn.execute(
                    f"INSERT INTO {t['term']} "
                    f"(term_uuid, term_text, term_type, lang, datatype_id) "
                    f"VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
                    term_uuid, term_text, term_type, lang, datatype_id,
                )
            return str(term_uuid)
        except Exception as e:
            logger.error("add_term(%s) failed: %s", space_id, e)
            return None

    async def get_term_uuid(self, space_id: str, term_text: str, term_type: str,
                            lang: Optional[str] = None,
                            datatype_id: Optional[int] = None) -> Optional[str]:
        term_uuid = _generate_term_uuid(term_text, term_type, lang, datatype_id)
        return str(term_uuid)

    async def delete_term(self, space_id: str, term_text: str, term_type: str,
                          lang: Optional[str] = None,
                          datatype_id: Optional[int] = None) -> bool:
        try:
            term_uuid = _generate_term_uuid(term_text, term_type, lang, datatype_id)
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                await conn.execute(
                    f"DELETE FROM {t['term']} WHERE term_uuid = $1", term_uuid,
                )
            return True
        except Exception as e:
            logger.error("delete_term(%s) failed: %s", space_id, e)
            return False

    # ==================================================================
    # RDF quad operations
    # ==================================================================

    async def add_rdf_quad(self, space_id: str, quad: Union[tuple, list]) -> bool:
        try:
            await self._ensure_graphs_registered(space_id, [quad])
            s, p, o, g = quad
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                # Atomic: term + quad + edge/frame sync run in one transaction so
                # a raise on any statement rolls back cleanly rather than leaving
                # the pooled connection in an aborted state (issue 019 hardening).
                async with conn.transaction():
                    # Ordered even for one quad: its four terms are four locks,
                    # and two single-quad writers sharing terms can cycle on
                    # them exactly as two batches can (`issues/152`).
                    term_ids = await self._ensure_terms(conn, t, [s, p, o, g])
                    s_uuid = term_ids[s]
                    p_uuid = term_ids[p]
                    o_uuid = term_ids[o]
                    g_uuid = term_ids[g]
                    await conn.execute(
                        f"INSERT INTO {t['rdf_quad']} "
                        f"(subject_uuid, predicate_uuid, object_uuid, context_uuid) "
                        f"VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                        s_uuid, p_uuid, o_uuid, g_uuid,
                    )
                    # Keep {space}_edge in sync — this path bypasses the bulk sync,
                    # so edge quads inserted here would otherwise never reach the
                    # edge table (see edge_table_integrity_bug). Cheap + idempotent.
                    # frame_entity is derived from the edge table, so sync it after.
                    from .sync_edge_table import sync_edge_table_after_insert
                    await sync_edge_table_after_insert(conn, space_id, [s_uuid])
                    from .sync_frame_slot_table import sync_frame_slot_after_edge_insert
                    await sync_frame_slot_after_edge_insert(conn, space_id, [s_uuid])
                    # entity_slot_sort is derived from edge as well (issues/096).
                    from .sync_entity_slot_sort import sync_entity_slot_sort_after_edge_insert
                    await sync_entity_slot_sort_after_edge_insert(conn, space_id, [s_uuid])
                    # entity_prop_sort indexes properties hanging straight off the
                    # entity, so it needs no edge table — but it re-derives, so it
                    # must run after the quad has landed.
                    from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                    from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                    await sync_entity_prop_sort_after_change(conn, space_id, [s_uuid])
                    await sync_frame_prop_sort_after_change(conn, space_id, [s_uuid])
                    # Stats too. The comment above explains why edge and
                    # frame_entity were added — "this path bypasses the bulk
                    # sync" — and stats were simply not part of that thought,
                    # so rdf_pred_stats and rdf_stats silently under-counted
                    # every quad inserted here. Same reasoning, same fix.
            self._invalidate_counts_for_quads(space_id, [quad])
            return True
        except Exception as e:
            logger.error("add_rdf_quad(%s) failed: %s", space_id, e)
            return False

    async def remove_rdf_quad(self, space_id: str, s: str, p: str, o: str, g: str) -> bool:
        # OUTSIDE the try. `_term_type_of` raises on a value it cannot type,
        # and the `except Exception` below turns everything into a logged
        # `return False` -- so a bad argument would become a silent "removed
        # nothing"/"not found", the exact failure this was meant to end. A DB
        # error is worth swallowing here; a caller error is not.
        s_uuid = _generate_term_uuid(str(s), self._term_type_of(s))
        p_uuid = _generate_term_uuid(str(p), self._term_type_of(p))
        o_uuid = _generate_term_uuid(str(o), self._term_type_of(o))
        g_uuid = _generate_term_uuid(str(g), self._term_type_of(g))
        try:
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                # Atomic, and the derived tables go first — frame_entity before
                # edge because it derives from it, and both before the quad is
                # gone because the sync helpers read it to know what to remove.
                # This path maintained nothing at all, the mirror of
                # add_rdf_quad, which syncs edge and frame_entity but not stats.
                async with conn.transaction():
                    from .sync_frame_slot_table import sync_frame_slot_before_delete
                    await sync_frame_slot_before_delete(conn, space_id, [s_uuid])
                    from .sync_entity_slot_sort import sync_entity_slot_sort_before_delete
                    await sync_entity_slot_sort_before_delete(conn, space_id, [s_uuid])
                    from .sync_edge_table import sync_edge_table_before_delete
                    await sync_edge_table_before_delete(conn, space_id, [s_uuid])
                    await conn.execute(
                        f"DELETE FROM {t['rdf_quad']} "
                        f"WHERE subject_uuid = $1 AND predicate_uuid = $2 "
                        f"AND object_uuid = $3 AND context_uuid = $4",
                        s_uuid, p_uuid, o_uuid, g_uuid,
                    )
                    # entity_prop_sort re-derives from the SURVIVING quads, so unlike
                    # every sync above it runs AFTER the delete: removing one value
                    # of a multi-valued property moves the stored MIN rather than
                    # clearing the row.
                    from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                    from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                    await sync_entity_prop_sort_after_change(conn, space_id, [s_uuid])
                    await sync_frame_prop_sort_after_change(conn, space_id, [s_uuid])
            self._invalidate_counts_for_quads(space_id, [(s, p, o, g)])
            return True
        except Exception as e:
            logger.error("remove_rdf_quad(%s) failed: %s", space_id, e)
            return False

    async def get_rdf_quad(self, space_id: str, s: str, p: str, o: str, g: str) -> bool:
        """Whether the quad exists.

        No caller in this repository, but it is `@abstractmethod` on
        `SpaceBackendInterface` and the other backends implement it, so it is
        contract rather than dead code — removing it stops this class being
        instantiable at all.

        Types every position from the term, like the remove paths. It used to
        force `'U'` on subject/predicate/graph and guess the object from three
        URI prefixes, so it could not find a quad whose subject or graph was a
        blank node, nor one whose object was a `file:`/`ftp:`/`mailto:` URI
        (`issues/135`).
        """
        # OUTSIDE the try. `_term_type_of` raises on a value it cannot type,
        # and the `except Exception` below turns everything into a logged
        # `return False` -- so a bad argument would become a silent "removed
        # nothing"/"not found", the exact failure this was meant to end. A DB
        # error is worth swallowing here; a caller error is not.
        s_uuid = _generate_term_uuid(str(s), self._term_type_of(s))
        p_uuid = _generate_term_uuid(str(p), self._term_type_of(p))
        o_uuid = _generate_term_uuid(str(o), self._term_type_of(o))
        g_uuid = _generate_term_uuid(str(g), self._term_type_of(g))
        try:
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                count = await conn.fetchval(
                    f"SELECT COUNT(*) FROM {t['rdf_quad']} "
                    f"WHERE subject_uuid = $1 AND predicate_uuid = $2 "
                    f"AND object_uuid = $3 AND context_uuid = $4",
                    s_uuid, p_uuid, o_uuid, g_uuid,
                )
            return count > 0
        except Exception as e:
            logger.error("get_rdf_quad(%s) failed: %s", space_id, e)
            return False

    async def _table_row_estimate(self, table: str) -> Optional[int]:
        """`reltuples` for one table, or None when it cannot be trusted.

        Shared by every whole-table count. See
        `get_rdf_quad_count_estimate` for the measurements and the reasons the
        None cases exist.
        """
        try:
            async with self._db._pool.acquire() as conn:
                est = await conn.fetchval(
                    "SELECT reltuples::bigint FROM pg_class WHERE relname = $1",
                    table)
        except Exception as e:
            logger.debug("row estimate for %s failed: %s", table, e)
            return None
        if est is None or est < 0:
            return None
        return int(est)

    async def get_rdf_quad_count_estimate(self, space_id: str) -> Optional[int]:
        """Row estimate for the space's whole quad table, from the catalog.

        `pg_class.reltuples` is what the planner uses, maintained by ANALYZE,
        VACUUM and autovacuum. It is a catalog lookup: 1.7 ms against 4,591 ms
        for `COUNT(*)` over 50.5M rows — 2,700x — and on this database it was
        EXACT for six of eight quad tables, 0.0001% out on a seventh, and 0.635%
        out on the one with recent deletes.

        Returns None when there is no usable estimate, which the caller must
        treat as "do the real count":

        * PostgreSQL 14+ stores **-1** for a table that has never been analysed,
          and one table here is in that state. Returning -1 as a triple count
          would display minus one triple;
        * a table absent from `pg_class` (dropped mid-flight) has no row at all.

        Deliberately NOT cached. It is already a catalog read, and caching an
        estimate would add staleness on top of staleness.
        """
        try:
            table = self.schema.get_table_names(space_id)['rdf_quad']
        except Exception as e:
            logger.debug("get_rdf_quad_count_estimate(%s) failed: %s", space_id, e)
            return None
        return await self._table_row_estimate(table)

    async def get_rdf_quad_count(self, space_id: str,
                                  graph_uri: Optional[str] = None) -> int:
        """Exact quad count, CACHED — it is an unavoidable full count.

        `COUNT(*)` over a graph is O(the graph): measured 4,591 ms for the 50.5M
        quads of `sp_lead_synth_100k`. That is not a bad query, it is what an
        exact count costs, and no index removes it.

        It matters because this is on the DASHBOARD path. `list_graphs` calls it
        once per graph and the dashboard calls `list_graphs` once per space —
        67 of them, concurrently, which is the ~20 s page load reported from the
        UI.

        So it is cached rather than optimised. The cache already exists and its
        invalidation is already wired into every write path
        (`vitalgraphapp_impl` calls `invalidate_graph` / `invalidate_space`); it
        simply was not used here. A stale total on a dashboard is acceptable;
        the 15 minute TTL bounds it, and a write to the graph clears it at once.

        NOT cached on failure. A count that errored and cached as 0 is
        indistinguishable from a genuinely empty graph, which is the same class
        of bug as `issues/082`.
        """
        from ...cache.count_cache import _count_cache

        # Space-wide: the catalog estimate answers this directly and costs a
        # lookup. Only for the WHOLE table — there is no per-context estimate,
        # so a graph-scoped count still does the real work.
        if graph_uri is None:
            est = await self.get_rdf_quad_count_estimate(space_id)
            if est is not None:
                return est

        # Only a GRAPH-scoped count is cached, and that is deliberate.
        # Invalidation is per (space, graph): `invalidate_graph` clears keys
        # whose graph matches, so an entry stored under a synthetic
        # "whole space" graph id would survive every write and go stale until
        # the TTL. The whole-space case is answered by the catalog estimate
        # above anyway; this fall-through only runs when the table has never
        # been analysed, which is rare and correct to compute each time.
        cache_key = None
        if graph_uri is not None:
            cache_key = _count_cache.query_hash(
                f"rdf_quad_count::{space_id}::{graph_uri}")
            cached = _count_cache.get(space_id, graph_uri, cache_key)
            if cached is not None:
                return cached

        try:
            t = self.schema.get_table_names(space_id)
            async with self._db._pool.acquire() as conn:
                if graph_uri:
                    g_uuid = _generate_term_uuid(graph_uri, 'U')
                    count = await conn.fetchval(
                        f"SELECT COUNT(*) FROM {t['rdf_quad']} "
                        f"WHERE context_uuid = $1", g_uuid,
                    )
                else:
                    count = await conn.fetchval(
                        f"SELECT COUNT(*) FROM {t['rdf_quad']}"
                    )
        except Exception as e:
            logger.error("get_rdf_quad_count(%s) failed: %s", space_id, e)
            return 0

        count = int(count or 0)
        if cache_key is not None:
            _count_cache.put(space_id, graph_uri, cache_key, count)
        return count

    @staticmethod
    def _invalidate_counts_for_quads(space_id: str, quads) -> None:
        """Clear cached counts for every graph these quads touched.

        The counts behind the dashboard and the space pages are cached because
        an exact `COUNT(*)` over a graph is O(the graph). That is only sound if
        a write clears them: a stale count after an INSERT under-reports, and
        after a DELETE it reads as data that is still present.

        `clear_graph` and `drop_graph` already did this; the BATCH quad paths —
        which are how bulk load, import and the entity endpoints actually write
        — did not, so a cached count survived every ordinary write. Caught by
        `tests/integration/test_count_cache_invalidation.py`, which asserts
        against the real write path rather than calling `invalidate_graph`
        directly.

        Best effort: a cache failure must never fail a write that has already
        committed.
        """
        try:
            from ...cache.count_cache import _count_cache
            contexts = set()
            for q in quads or ():
                if len(q) >= 4 and q[3] is not None:
                    contexts.add(str(q[3]))
            for ctx in contexts:
                _count_cache.invalidate_graph(space_id, ctx)
        except Exception as e:      # pragma: no cover - defensive
            logger.debug("count cache invalidation skipped for %s: %s", space_id, e)

    async def add_rdf_quads_batch(self, space_id: str,
                                   quads: List[Tuple[Identifier, Identifier, Identifier, Identifier]],
                                   auto_commit: bool = True,
                                   verify_count: bool = False,
                                   connection=None) -> int:
        try:
            await self._ensure_graphs_registered(space_id, quads, connection=connection)
            t = self.schema.get_table_names(space_id)
            inserted = 0

            subjects: set = set()
            # Rows actually inserted, for the stats sync below. Only the ones
            # that really landed: ON CONFLICT DO NOTHING means a duplicate quad
            # inserts no row, and counting it would inflate rdf_stats.
            inserted_rows: list = []

            async def _do(conn):
                nonlocal inserted
                from .write_activity import mark_large_write
                await mark_large_write(conn, len(quads))     # plan P1.5
                # ALL of the batch's terms first, in term_uuid order. Resolving
                # them per quad inside the loop locked the term PK in quad
                # order, which deadlocked two concurrent writers sharing terms
                # (`issues/152`). Also collapses 4 statements per quad into one
                # deduplicated executemany.
                term_ids = await self._ensure_terms(
                    conn, t, [x for quad in quads for x in quad[:4]])
                for s, p, o, g in quads:
                    s_uuid = term_ids[s]
                    p_uuid = term_ids[p]
                    o_uuid = term_ids[o]
                    g_uuid = term_ids[g]
                    result = await conn.execute(
                        f"INSERT INTO {t['rdf_quad']} "
                        f"(subject_uuid, predicate_uuid, object_uuid, context_uuid) "
                        f"VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                        s_uuid, p_uuid, o_uuid, g_uuid,
                    )
                    # asyncpg returns "INSERT <oid> <count>", so `'INSERT' in
                    # result` is true for INSERT 0 0 as well — the suppressed
                    # row counted as written. Harmless while the ON CONFLICT
                    # could never fire (nothing was ever suppressed); wrong the
                    # moment the key actually enforces (s,p,o,c), which is
                    # exactly when rdf_stats would start over-counting. Parse
                    # the count.
                    if result and result.rsplit(" ", 1)[-1].isdigit() \
                            and int(result.rsplit(" ", 1)[-1]) > 0:
                        inserted += 1
                        inserted_rows.append((s_uuid, p_uuid, o_uuid, g_uuid))
                    subjects.add(s_uuid)
                # Keep {space}_edge in sync — this path bypasses the bulk sync,
                # so edge quads inserted here would otherwise never reach the
                # edge table (see edge_table_integrity_bug). Idempotent
                # (ON CONFLICT DO NOTHING), bounded by this batch's subjects.
                # frame_entity is derived from the edge table, so sync it after.
                if subjects:
                    from .sync_edge_table import sync_edge_table_after_insert
                    await sync_edge_table_after_insert(conn, space_id, list(subjects))
                    from .sync_frame_slot_table import sync_frame_slot_after_edge_insert
                    await sync_frame_slot_after_edge_insert(conn, space_id, list(subjects))
                    from .sync_entity_slot_sort import sync_entity_slot_sort_after_edge_insert
                    await sync_entity_slot_sort_after_edge_insert(conn, space_id, list(subjects))
                    from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                    from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                    await sync_entity_prop_sort_after_change(conn, space_id, list(subjects))
                    await sync_frame_prop_sort_after_change(conn, space_id, list(subjects))
                # rdf_stats is deliberately NOT synced here. This comment used
                # to explain why it was: "nothing self-heals stats: the
                # maintenance job prunes them and never resyncs". That premise
                # is gone — `recompute_stats_tables` rebuilds the whole table on
                # a per-space schedule and is the only writer (`issues/142`).
                #
                # Leaving them stale is the designed trade. A stale count does
                # not produce a wrong answer, it produces a wrong PLAN; an
                # incrementally maintained one produced a wrong plan too, and
                # silently, because it decremented on delete and refused to
                # re-add for a pruned predicate until the table drained to
                # single digits. Stale and rebuilt on a clock beats drifting.

            await self._prefetch_unless_done(space_id, quads)   # P1.3
            if connection:
                # Caller owns the connection/transaction — don't open a nested one.
                await _do(connection)
            else:
                # We own the connection: run the whole batch (terms + quads +
                # edge/frame sync) atomically so a raise on any statement rolls
                # back cleanly instead of poisoning the pooled connection.
                async with self._db._pool.acquire() as conn:
                    async with conn.transaction():
                        await _do(conn)

            self._invalidate_counts_for_quads(space_id, quads)
            return inserted
        except Exception as e:
            logger.error("add_rdf_quads_batch(%s) failed: %s", space_id, e)
            # RAISE, do not return 0. A count of 0 is a truthful answer to
            # "how many were written" only when nothing was ASKED for; on a
            # failure it is indistinguishable from a no-op, and every caller
            # above has to guess. issues/100 spent two days on six searches
            # that returned nothing because this returned 0 here, a caller
            # discarded it, and the API reported success. The callers already
            # have `except Exception` blocks written for this.
            raise

    async def prefetch_write(self, space_id: str, quads) -> Optional[dict]:
        """Warm the index pages a write of `quads` will touch, in parallel.

        Write-performance plan P1.3; see `write_prefetch.py`. Best effort and
        read-only: it never raises and never changes a result. A caller that
        opens its own transaction or takes an entity lock before writing calls
        this FIRST, so the lock is held for a warm insert. The write entry
        points that open their own transaction call it themselves.
        """
        from .write_prefetch import mark_prefetched, prefetch_quads
        out = await prefetch_quads(self._db, space_id, quads)
        mark_prefetched(space_id)
        return out

    async def _prefetch_unless_done(self, space_id: str, quads) -> None:
        """The write path's own prefetch, skipped once if the caller ran one
        before its transaction (`write_prefetch.consume_prefetched`)."""
        from .write_prefetch import consume_prefetched, prefetch_quads
        if not consume_prefetched(space_id):
            await prefetch_quads(self._db, space_id, quads)

    async def add_rdf_quads_batch_bulk(self, space_id: str,
                                       quads: List[Tuple[Identifier, Identifier, Identifier, Identifier]],
                                       connection=None,
                                       rebuild_indexes: Optional[bool] = None,
                                       stats_sink: Optional[list] = None) -> int:
        """Batched insert: resolve datatypes, then insert terms + quads.

        All work happens inside a single transaction.  The term/quad insert
        strategy is chosen from load context (see ``bulk_load``):

        - ``rebuild_indexes=None`` (default, auto): a large batch (>=
          ``REBUILD_MIN_QUADS``) into a currently-**empty** space drops the
          secondary indexes, COPYs, and rebuilds them once (fast initial load);
          otherwise an incremental, index-live insert that never disrupts
          reads: one set-based statement per table at ``UNNEST_MIN_ROWS`` rows
          or more, executemany below that (issues/271).
        - ``rebuild_indexes=True``: force the drop→COPY→rebuild path (operator
          maintenance-window load into a non-empty space — disrupts reads).
        - ``rebuild_indexes=False``: never rebuild; incremental as above.
        """
        if not quads:
            return 0

        try:
            import time as _time
            _t0 = _time.monotonic()

            t = self.schema.get_table_names(space_id)

            # ------------------------------------------------------------------
            # 0. Stamp server-managed properties on any KGEntity the batch
            #    introduces, BEFORE anything else looks at `quads`.
            #
            #    These four are server-managed, so every KGEntity acquires them
            #    eventually. Doing it here rather than in the background
            #    backfill means they ride the same COPY, the same index rebuild
            #    and the same transaction — and, critically, they are in
            #    `quad_rows` for the write itself. Added
            #    afterwards by raw SQL they were not: measured on two freshly
            #    loaded fixtures, `rdf_pred_stats` held 21 of 24 predicates,
            #    missing exactly these three at 10,000 rows each, so every
            #    consumer keyed on pred_stats lost them silently.
            #
            #    It must precede the datatype scan below, or the xsd:dateTime of
            #    a creation time never reaches `dt_map` and the literal is
            #    stored untyped.
            try:
                from ...kg_impl.kg_server_properties import (
                    server_property_quads_for_import)
                from datetime import timezone as _tz
                _extra = server_property_quads_for_import(
                    quads, datetime.now(_tz.utc))
                if _extra:
                    quads = list(quads) + _extra
                    logger.debug("bulk insert: stamped %d server-property quad(s)",
                                 len(_extra))
            except Exception as exc:
                # An import that loses a server property is recoverable — the
                # backfill task still exists and will catch it. An import that
                # FAILS because of one is not.
                logger.warning("server-property stamping skipped: %s", exc)

            # 1. Collect unique datatype URIs from Literal objects
            # ------------------------------------------------------------------
            datatype_uris: set = set()
            for _s, _p, _o, _g in quads:
                for term in (_s, _p, _o, _g):
                    if isinstance(term, Literal) and term.datatype:
                        datatype_uris.add(str(term.datatype))

            # ------------------------------------------------------------------
            # 2. Resolve datatype URIs → integer IDs (one query per unique URI)
            # ------------------------------------------------------------------
            async def _resolve_all_datatypes(conn) -> Dict[str, int]:
                dt_map: Dict[str, int] = {}
                for uri in datatype_uris:
                    row = await conn.fetchrow(
                        f"SELECT datatype_id FROM {t['datatype']} WHERE datatype_uri = $1",
                        uri,
                    )
                    if row:
                        dt_map[uri] = row['datatype_id']
                    else:
                        dt_map[uri] = await conn.fetchval(
                            f"INSERT INTO {t['datatype']} (datatype_uri) "
                            f"VALUES ($1) ON CONFLICT (datatype_uri) "
                            f"DO UPDATE SET datatype_uri = EXCLUDED.datatype_uri "
                            f"RETURNING datatype_id",
                            uri,
                        )
                return dt_map

            # ------------------------------------------------------------------
            # 3. Build term rows + quad rows in Python (CPU-only, no I/O)
            # ------------------------------------------------------------------
            # Memoised per write (issues/271): a batch repeats its predicates,
            # its graph and many objects, so of the 4 x quads classifications
            # most are the same term again. `dt_map` is fixed for the write.
            _classified: Dict[Any, tuple] = {}

            def _classify(term, dt_map):
                r = _classified.get(term)
                if r is None:
                    r = _classified[term] = classify_term(term, dt_map)
                return r

            async def _do_bulk(conn):
                _wal0 = await _wal_insert_pos(conn)
                # Tell the maintenance job a large write is in flight, until
                # this transaction ends, so it holds its next full-space step
                # back (`write_activity`; plan P1.5).
                from .write_activity import mark_large_write
                await mark_large_write(conn, len(quads))
                # On the write's own connection and transaction (`issues/274`).
                await self._ensure_graphs_registered(space_id, quads, connection=conn)
                dt_map = await _resolve_all_datatypes(conn)
                _t1 = _time.monotonic()

                # Deduplicate terms by UUID
                seen_terms: Dict[uuid.UUID, tuple] = {}
                quad_rows = []

                for s, p, o, g in quads:
                    s_uuid, s_text, s_type, s_lang, s_dt = _classify(s, dt_map)
                    p_uuid, p_text, p_type, p_lang, p_dt = _classify(p, dt_map)
                    o_uuid, o_text, o_type, o_lang, o_dt = _classify(o, dt_map)
                    g_uuid, g_text, g_type, g_lang, g_dt = _classify(g, dt_map)

                    for row in (
                        (s_uuid, s_text, s_type, s_lang, s_dt),
                        (p_uuid, p_text, p_type, p_lang, p_dt),
                        (o_uuid, o_text, o_type, o_lang, o_dt),
                        (g_uuid, g_text, g_type, g_lang, g_dt),
                    ):
                        if row[0] not in seen_terms:
                            seen_terms[row[0]] = row

                    quad_rows.append((s_uuid, p_uuid, o_uuid, g_uuid))

                _t2 = _time.monotonic()

                # Insert terms + quads via the context-appropriate strategy.
                from .bulk_load import (
                    REBUILD_MIN_QUADS, UNNEST_MIN_ROWS,
                    insert_terms_quads_executemany, insert_terms_quads_unnest,
                    bulk_load_with_index_rebuild)
                # Sorted by term_uuid: `seen_terms` is keyed in first-seen order, so
                # two batches sharing new terms inserted them in different orders and
                # could deadlock on the term PK the same way the stats tables did
                # (issues/115).
                term_args = [seen_terms[k] for k in sorted(seen_terms)]

                # One queue write for the batch, not one trigger firing per
                # executed row of the `executemany` strategy (`issues/291`).
                from ...vectorization.index_sync_trigger import captured_explicitly
                async with captured_explicitly(
                        conn, space_id, {(r[3], r[0]) for r in quad_rows}):
                    use_rebuild = rebuild_indexes
                    quad_empty = term_empty = False
                    # The terms this write CREATED, from the term insert's
                    # RETURNING (incremental strategies only). A subject in it
                    # is new to the space, which lets the derived-table syncs
                    # below skip probes for rows that cannot exist
                    # (`uw_write_random_key_locality_plan.md` P1.1). None:
                    # unknown, every sync takes its full path.
                    new_terms: Optional[set] = None
                    if use_rebuild is None:  # auto: only for a large load into an empty space
                        if len(quad_rows) >= REBUILD_MIN_QUADS:
                            quad_empty = not await conn.fetchval(
                                f"SELECT EXISTS(SELECT 1 FROM {t['rdf_quad']} LIMIT 1)")
                            use_rebuild = quad_empty
                        else:
                            use_rebuild = False

                    if use_rebuild:
                        # Direct-COPY terms only when the term table is also empty
                        # (else a recurring term_uuid would collide on its PK).
                        term_empty = not await conn.fetchval(
                            f"SELECT EXISTS(SELECT 1 FROM {t['term']} LIMIT 1)")
                        await bulk_load_with_index_rebuild(
                            conn, t, term_args, quad_rows,
                            self.schema.drop_space_indexes_sql(space_id),
                            self.schema.create_space_indexes_sql(space_id),
                            terms_direct=term_empty)
                        _strategy = "copy+rebuild"
                    elif len(term_args) + len(quad_rows) >= UNNEST_MIN_ROWS:
                        new_terms = set()
                        await insert_terms_quads_unnest(
                            conn, t, term_args, quad_rows, new_terms_out=new_terms)
                        _strategy = "unnest"
                    else:
                        new_terms = set()
                        await insert_terms_quads_executemany(
                            conn, t, term_args, quad_rows, new_terms_out=new_terms)
                        _strategy = "executemany"
                _t3 = _time.monotonic()
                _t4 = _t3  # term/quad insert is one fused strategy call
                _wal1 = await _wal_insert_pos(conn)

                # Sync edge table with newly inserted subjects
                from .sync_edge_table import (
                    edge_rows_from_quads, insert_edge_rows,
                    sync_edge_table_after_insert)
                unique_subjects = list({row[0] for row in quad_rows})
                # SUBJECTS NEW TO THE SPACE: this write created their term, so
                # no stored quad, edge row or derived row names them (see
                # `bulk_load._insert_terms_unnest`). Their edge rows come from
                # the batch itself, and the syncs skip what can only find rows
                # of existing subjects. The rest take the full path. Never
                # inferred from the caller ("the entity had no members"): a
                # client may point an edge at an object before writing it, or
                # reuse an object's URI under another entity or graph.
                new_subjects = ({u for u in unique_subjects if u in new_terms}
                                if new_terms else set())
                all_new = bool(unique_subjects) and len(new_subjects) == len(unique_subjects)
                new_edges = (edge_rows_from_quads(quad_rows, new_subjects)
                             if new_subjects else [])
                edge_inserted = await insert_edge_rows(conn, space_id, new_edges)
                edge_inserted += await sync_edge_table_after_insert(
                    conn, space_id,
                    [u for u in unique_subjects if u not in new_subjects])
                _t5 = _time.monotonic()

                # The syncs' own tables: each warms its index leaves on the
                # prefetch pool just before its INSERT (P1.3 step 3).
                from .write_prefetch import derived_warmer
                warm = derived_warmer(self._db, space_id, len(quad_rows))

                # Sync frame_entity table (depends on edge table)
                from .sync_frame_slot_table import sync_frame_slot_after_edge_insert
                fe_inserted = await sync_frame_slot_after_edge_insert(
                    conn, space_id, unique_subjects,
                    frames=[e[1] for e in new_edges] if all_new else None,
                    warm=warm)
                _t5b = _time.monotonic()

                # Sync entity_slot_sort (also depends on the edge table)
                from .sync_entity_slot_sort import sync_entity_slot_sort_after_edge_insert
                await sync_entity_slot_sort_after_edge_insert(
                    conn, space_id, unique_subjects,
                    new_subjects=new_subjects if all_new else None,
                    new_edges=new_edges if all_new else None, warm=warm)
                _t5c = _time.monotonic()

                from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                await sync_entity_prop_sort_after_change(
                    conn, space_id, unique_subjects, new_subjects=new_subjects)
                _t5d = _time.monotonic()
                await sync_frame_prop_sort_after_change(
                    conn, space_id, unique_subjects, new_subjects=new_subjects,
                    warm=warm)
                _t5e = _time.monotonic()
                if warm is not None and warm.done:
                    logger.info("⏱️  write prefetch %s, derived tables: %s",
                                space_id, warm.summary())

                # Sync stats tables
                # See the note in remove_rdf_quads_batch_bulk: a caller that
                # keeps working after this returns holds the hot rows for the
                # rest of its transaction, so it can take the deltas instead
                # and apply them once, at the end (issues/115).

                # Value histograms, for a BULK load only.
                #
                # Nothing on any write path used to build these — only an
                # explicit `resync_all`. So a space loaded through the API had
                # no histograms at all, `estimate_range` returned None for every
                # range, and the traversal criterion gate (which requires a
                # MEASURED criterion) declined every range criterion it saw. The
                # whole range-selectivity mechanism was dormant on exactly the
                # spaces that got their data through the product.
                #
                # A full rebuild is the only option — bucket BOUNDARIES move as
                # the distribution does, so there is no incremental form (see
                # `stats_table_freshness_plan.md`, candidate 4, rejected for
                # that reason). Measured: 1.3 s on 2.5M quads, 9.3 s on 19.6M.
                # Trivial next to the load it follows, and far too expensive per
                # small write.
                #
                # Hence the size gate, which splits the work between the two
                # mechanisms by what each is good at:
                #   * a BULK batch rebuilds, so the histograms are accurate;
                #   * smaller writes leave them alone, and `apply_freshness`
                #     scales for the growth or withdraws on a shape change, so
                #     they stay SAFE until the next bulk load, resync, or the
                #     maintenance job's drift rebuild.
                #
                # "Bulk" is RELATIVE to the space (`issues/377`). The rebuild
                # scans the whole space, inside this transaction and under the
                # caller's entity lock; gated on batch size alone, every
                # ~10,000-quad write into a large space paid 10-103 s for it.
                from .sync_value_stats import (
                    WRITE_REBUILD_MIN_GROWTH, quad_rows_estimate,
                    write_rebuilds_histograms)
                _rebuild_hist = False
                if len(quad_rows) >= REBUILD_MIN_QUADS:
                    _before = 0 if quad_empty else None
                    if not quad_empty:
                        try:
                            # A savepoint: a failed probe must not abort the
                            # write's transaction. A failed probe skips the
                            # rebuild (maintenance covers it); a table never
                            # analysed (None) is new, so it rebuilds.
                            async with conn.transaction():
                                _before = await quad_rows_estimate(
                                    conn, t['rdf_quad'])
                            _rebuild_hist = write_rebuilds_histograms(
                                len(quad_rows), REBUILD_MIN_QUADS, _before)
                        except Exception as exc:
                            logger.warning(
                                "value histogram rebuild skipped for %s: quad "
                                "estimate failed: %s", space_id,
                                describe_exception(exc))
                    else:
                        _rebuild_hist = True
                    if not _rebuild_hist:
                        logger.info(
                            "bulk insert: %d quads into ~%s, under %.0f%% "
                            "growth; value histograms left to freshness "
                            "scaling and the maintenance rebuild",
                            len(quad_rows), _before,
                            WRITE_REBUILD_MIN_GROWTH * 100)
                if _rebuild_hist:
                    try:
                        from .sync_value_stats import resync_value_stats
                        _vs = await resync_value_stats(conn, space_id)
                        # The rebuild moves the reference every cached freshness
                        # verdict was taken against, so the verdicts have to go
                        # with it — a surviving "stale" would keep withdrawing
                        # estimates from a histogram just made correct.
                        from .generator import invalidate_stats_cache
                        invalidate_stats_cache(space_id)
                        logger.info("bulk insert: rebuilt value histograms (%s)",
                                    _vs)
                    except Exception as exc:
                        # A missing histogram degrades an estimate to an exact
                        # count. It must never fail the load that produced the
                        # data.
                        # The exception, not just its text: a client-side
                        # `command_timeout` is a TimeoutError whose message is
                        # empty, and 51 of these logged nothing at all.
                        logger.warning("value histogram rebuild skipped for "
                                       "%s: %s", space_id,
                                       describe_exception(exc))
                _t6 = _time.monotonic()
                _wal2 = await _wal_insert_pos(conn)

                # One phase per sync (issues/271). The last three used to be
                # logged together as `stats_sync`, which they are not: the
                # stats tables are not written here at all, and the label sent
                # the 2026-10-16 analysis looking for a stats cost that did not
                # exist. WAL is logged because it, not CPU, is what a large
                # write into a served table mostly costs.
                logger.info(
                    "⏱️  BULK insert: dt_resolve=%.3fs  classify=%.3fs  "
                    "tq_insert=%.3fs [%s] (%d terms + %d quads)  "
                    "new_subjects=%d/%d  "
                    "edge_sync=%.3fs (%d)  fe_sync=%.3fs (%d)  "
                    "slot_sort_sync=%.3fs  eprop_sync=%.3fs  fprop_sync=%.3fs  "
                    "histograms=%.3fs  wal=%s/%s MB (insert/total)  total=%.3fs",
                    _t1 - _t0, _t2 - _t1, _t3 - _t2, _strategy,
                    len(term_args), len(quad_rows),
                    len(new_subjects), len(unique_subjects),
                    _t5 - _t4, edge_inserted,
                    _t5b - _t5, fe_inserted,
                    _t5c - _t5b, _t5d - _t5c, _t5e - _t5d, _t6 - _t5e,
                    _wal_mb(_wal0, _wal1), _wal_mb(_wal0, _wal2), _t6 - _t0,
                )
                return len(quad_rows)

            # Prefetch first (P1.3), unless the caller already did, before
            # its own transaction and locks. Under a caller's transaction it
            # still pays: parallel reads now beat serial cold reads in the insert.
            await self._prefetch_unless_done(space_id, quads)
            if connection:
                # The caller owns this transaction, so it owns the retry too.
                count = await _do_bulk(connection)
            else:
                from .deadlock_retry import with_deadlock_retry
                count = await with_deadlock_retry(
                    self._db._pool, _do_bulk,
                    what=f"add_rdf_quads_batch_bulk({space_id})")

            # Track row changes for auto-ANALYZE.
            #
            # SCHEDULED, NEVER AWAITED (`issues/253`). This block used to acquire
            # an internal connection and `await maybe_analyze(...)` here, under a
            # comment claiming it was "outside transaction" — true only when THIS
            # function opened the transaction. Every caller passing `connection=`
            # still had its write transaction open, so the write's session sat
            # IDLE IN TRANSACTION for the whole ANALYZE. Production ANALYZEs
            # `rdf_quad` and `term` for 60-98 s each while
            # `idle_in_transaction_session_timeout` is 60 s, which cost five
            # confirmed lost writes in one day.
            from .auto_analyze import record_changes, schedule_maybe_analyze
            record_changes(space_id, count)
            self._invalidate_counts_for_quads(space_id, quads)
            # INTERNAL pool, not the request pool (`issues/231`). ANALYZE is
            # deferrable and self-serialising; on the request pool a burst of
            # writers stacks ANALYZE on connections readers need. The pool is
            # chosen inside the scheduler, which also checks the change threshold
            # BEFORE acquiring anything — the old shape paid an acquisition on
            # every write to discover there was nothing to do.
            schedule_maybe_analyze(self._db, space_id,
                                   pg_config=self.postgresql_config)
            return count

        except Exception as e:
            logger.error("add_rdf_quads_batch_bulk(%s) failed: %s", space_id, e)
            # RAISE, do not return 0. A count of 0 is a truthful answer to
            # "how many were written" only when nothing was ASKED for; on a
            # failure it is indistinguishable from a no-op, and every caller
            # above has to guess. issues/100 spent two days on six searches
            # that returned nothing because this returned 0 here, a caller
            # discarded it, and the API reported success. The callers already
            # have `except Exception` blocks written for this.
            raise

    async def check_subjects_exist(self, space_id: str, graph_id: str,
                                    uris: List[str]) -> List[str]:
        """Return the subset of *uris* that already appear as subjects in *graph_id*.

        Uses a single SQL query with ``ANY($1)`` on an array of term UUIDs,
        avoiding the SPARQL pipeline entirely.
        """
        if not uris:
            return []
        try:
            t = self.schema.get_table_names(space_id)
            # Generate deterministic UUIDs for all candidate URIs (all are URIRefs → type 'U')
            uri_uuids = [_generate_term_uuid(uri, 'U') for uri in uris]
            # Graph context UUID
            g_uuid = _generate_term_uuid(graph_id, 'U')

            async with self._db._pool.acquire() as conn:
                rows = await conn.fetch(
                    f"SELECT DISTINCT t.term_text "
                    f"FROM {t['rdf_quad']} q "
                    f"JOIN {t['term']} t ON t.term_uuid = q.subject_uuid "
                    f"WHERE q.subject_uuid = ANY($1) AND q.context_uuid = $2",
                    uri_uuids, g_uuid,
                )
            return [row['term_text'] for row in rows]
        except Exception as e:
            logger.error("check_subjects_exist(%s) failed: %s", space_id, e)
            return []

    async def delete_entity_graph_bulk(self, space_id: str, graph_id: str,
                                       entity_uri: str, conn=None,
                                       collected_uris: Optional[List[str]] = None,
                                       if_unmodified_since: Optional[str] = None,
                                       entity_only: bool = False) -> int:
        """Delete all quads belonging to an entity graph in one SQL operation.

        Finds all subjects whose ``hasKGGraphURI`` points to *entity_uri*,
        then deletes every quad with those subjects (within the given graph
        context) in a single ``DELETE … WHERE subject_uuid = ANY(…)`` call.
        Returns the number of deleted quads; 0 means there was nothing to
        delete. A failure RAISES, so 0 is never a failure.

        ``collected_uris``, if given, receives the URI of every subject this
        deleted, after the commit. FTS rows are cleaned here, in the
        transaction, but vector, geo and fuzzy rows are cleaned per subject by
        the caller's auto-sync, which needs the members and not just the entity
        (`issues/256`). Without this the caller handed auto-sync
        ``[entity_uri]`` alone, and every slot's vector row outlived the entity.

        ``entity_only`` deletes the ENTITY SUBJECT alone, and REFUSES
        (`DeleteRefused`) when anything else names it in `hasKGGraphURI`
        (`issues/256`, delete decision 1). That form used to be a SPARQL read
        plus a quad-level delete with no lock, and it left every frame, slot and
        edge behind pointing at a deleted entity. The member check runs here,
        after the lock, because a frame create takes the same lock: checked
        anywhere earlier, a create landing in between would be orphaned by the
        delete the check had just allowed.

        ``if_unmodified_since`` refuses the delete (`StaleWrite`) if the entity's
        modification time has moved since the caller read it, compared after the
        lock as the writes do (`issues/253`). An entity that is not there is not
        compared: deleting what is already gone is a NO_OP, not a conflict.
        """
        import time as _time
        _t0 = _time.monotonic()
        try:
            t = self.schema.get_table_names(space_id)
            g_uuid = _generate_term_uuid(graph_id, 'U')
            # Predicate UUID for hasKGGraphURI
            HAS_KG_GRAPH_URI = 'http://vital.ai/ontology/haley-ai-kg#hasKGGraphURI'
            p_uuid = _generate_term_uuid(HAS_KG_GRAPH_URI, 'U')
            # Object UUID for the entity URI value
            entity_uuid = _generate_term_uuid(entity_uri, 'U')

            async def _do_delete(conn):
                # Step 0: SERIALIZE ON THE ENTITY (`issues/174`).
                #
                # Steps 1 and 2 are a read followed by a write: membership is
                # resolved from `hasKGGraphURI`, then those subjects are
                # deleted. The transaction makes that atomic, not exclusive —
                # an upsert committing in between adds subjects this delete
                # will never see, leaving orphaned rows under an entity that
                # reports as deleted. The comment below already concedes the
                # read is "a snapshot of ONE mutable predicate"; this is what
                # stops the snapshot going stale before it is acted on.
                #
                # Same lock and same ordering as the upsert path (issues/173),
                # so a delete and an upsert racing for one entity serialize
                # against each other rather than interleaving.
                from .entity_lock import lock_entities
                await lock_entities(conn, [entity_uri])

                from ...kg_impl.kg_backend_utils import _compare_stamp, DeleteRefused
                present = await conn.fetchval(
                    f"SELECT 1 FROM {t['rdf_quad']} "
                    f"WHERE subject_uuid = $1 AND context_uuid = $2 LIMIT 1",
                    entity_uuid, g_uuid)
                if entity_only:
                    if not present:
                        return None
                    members = await conn.fetchval(
                        f"SELECT count(DISTINCT subject_uuid) FROM {t['rdf_quad']} "
                        f"WHERE predicate_uuid = $1 AND object_uuid = $2 "
                        f"AND context_uuid = $3 AND subject_uuid <> $2",
                        p_uuid, entity_uuid, g_uuid)
                    if members:
                        raise DeleteRefused(
                            f"Entity {entity_uri} has {members} member(s) (frames, "
                            f"slots, edges) that would be left pointing at a "
                            f"deleted entity; nothing was deleted. Delete it with "
                            f"delete_entity_graph=true.")
                if if_unmodified_since is not None and present:
                    await _compare_stamp(conn, space_id, graph_id, entity_uri,
                                         if_unmodified_since)

                # Step 1: Find all subject UUIDs with hasKGGraphURI = entity_uri
                if entity_only:
                    subject_uuids = [entity_uuid]
                else:
                    subject_rows = await conn.fetch(
                        f"SELECT DISTINCT subject_uuid FROM {t['rdf_quad']} "
                        f"WHERE predicate_uuid = $1 AND object_uuid = $2 AND context_uuid = $3",
                        p_uuid, entity_uuid, g_uuid,
                    )
                    subject_uuids = [row['subject_uuid'] for row in subject_rows]

                # THE ENTITY ITSELF, unconditionally. Membership above is a
                # snapshot of ONE mutable predicate, and the entity appears
                # in it only if it carries its own self-link — which
                # `issues/091` established entities systematically did not,
                # 619 of them across 12 spaces. Without this, deleting such
                # an entity's graph removed every member and left the root
                # behind: a typed object with nothing under it.
                if entity_uuid not in subject_uuids:
                    subject_uuids.append(entity_uuid)

                if not subject_uuids:
                    logger.warning("delete_entity_graph_bulk: no subjects found for %s", entity_uri)
                    return None

                # Step 2: Sync frame_entity table — remove before edge rows
                from .sync_frame_slot_table import sync_frame_slot_before_delete
                await sync_frame_slot_before_delete(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)

                # Step 2a: entity_slot_sort, also before the edge rows go —
                # it resolves a touched slot back through the edge table.
                from .sync_entity_slot_sort import sync_entity_slot_sort_before_delete
                await sync_entity_slot_sort_before_delete(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)

                # Step 2b: Sync edge table — remove edge rows before quads
                from .sync_edge_table import sync_edge_table_before_delete
                edge_deleted = await sync_edge_table_before_delete(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)

                # FTS rows are keyed on the SUBJECT, and the subjects here are
                # the entity's frames and slots. Nothing upstream cleans them:
                # the endpoint's auto-sync is handed ENTITY uris, which carry no
                # FTS row, so every slot row outlived its data (`issues/217`,
                # bulk path). Same transaction as the delete on purpose.
                from .sync_fts_delete import sync_fts_before_delete
                await sync_fts_before_delete(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)

                # Step 3 (fused): DELETE ... RETURNING, then decrement stats
                # from the rows actually deleted — avoids the separate
                # read-before-delete scan of the same rows (100x mitigation #10;
                # halves delete-path I/O). Edge/frame_entity sync stayed BEFORE
                # the delete (they need the quads); only stats moves after.
                deleted_rows = await conn.fetch(
                    f"DELETE FROM {t['rdf_quad']} "
                    f"WHERE subject_uuid = ANY($1) AND context_uuid = $2 "
                    f"RETURNING subject_uuid, predicate_uuid, object_uuid, context_uuid",
                    subject_uuids, g_uuid,
                )
                deleted = len(deleted_rows)

                # The members' URIs, for the caller's auto-sync. Resolved from
                # the term table, which the delete does not touch, and only for
                # subjects that had rows: a member uuid with nothing deleted was
                # never in the graph.
                _had_rows = list({r['subject_uuid'] for r in deleted_rows})
                member_uris = [r['term_text'] for r in await conn.fetch(
                    f"SELECT term_text FROM {t['term']} WHERE term_uuid = ANY($1)",
                    _had_rows)] if _had_rows else []

                # entity_prop_sort re-derives from the SURVIVING quads, so unlike
                # every sync above it runs AFTER the delete: removing one value
                # of a multi-valued property moves the stored MIN rather than
                # clearing the row.
                from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                await sync_entity_prop_sort_after_change(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)
                await sync_frame_prop_sort_after_change(
                    conn, space_id, subject_uuids, context_uuid=g_uuid)

                # VERIFY, because the membership query above cannot be
                # trusted to have seen the whole graph. It matches on a
                # single mutable predicate at one instant, so anything whose
                # grouping URI was missing, misdirected, or written after
                # this ran is not in `subject_uuids` and survives — pointing
                # at an entity that no longer exists.
                #
                # That residue is `issues/092`: 19 grouping targets across 4
                # spaces with members and no typed root, each reading as an
                # EMPTY entity graph. It went three months without an
                # explanation because nothing on the delete path ever looked
                # back to see whether the delete had finished.
                #
                # Reported, not deleted. Removing whatever still points at
                # the entity would be a second, unbounded pass over rows
                # this caller never named, and the safe half of the fix is
                # for the delete to stop being silent about it.
                orphaned = await conn.fetchval(
                    f"SELECT count(*) FROM {t['rdf_quad']} "
                    f"WHERE predicate_uuid = $1 AND object_uuid = $2 "
                    f"AND context_uuid = $3",
                    p_uuid, entity_uuid, g_uuid)
                if orphaned:
                    logger.warning(
                        "delete_entity_graph_bulk(%s, %s): %d quad(s) still "
                        "point at this entity via hasKGGraphURI after the "
                        "delete — their root is gone and they read as an "
                        "empty entity graph. See issues/092.",
                        space_id, entity_uri, orphaned)

                return subject_uuids, deleted, edge_deleted, member_uris

            # Retry a deadlock victim: this transaction takes stats-table
            # locks alongside a potentially large delete, and losing it
            # discards the whole delete (issues/115).
            # RETRY ONLY WHEN WE OWN THE TRANSACTION (`issues/175` class 2).
            #
            # `with_deadlock_retry` re-runs its body in a fresh transaction, which
            # is only sound while nothing else has work in flight. Given a
            # caller's connection there may be uncommitted work either side of
            # this call, and rolling back to retry would discard it silently —
            # so a composed delete runs ONCE and hands the deadlock to the caller,
            # who owns the unit and can decide.
            if conn is not None:
                _result = await _do_delete(conn)
            else:
                from .deadlock_retry import with_deadlock_retry
                _result = await with_deadlock_retry(
                    self._db._pool, _do_delete,
                    what=f"delete_entity_graph_bulk({space_id}, {entity_uri})")
            if _result is None:
                return 0
            subject_uuids, deleted, edge_deleted, member_uris = _result
            # After the commit, so a retried transaction cannot report its
            # members twice.
            if collected_uris is not None:
                collected_uris.extend(member_uris)

            _t1 = _time.monotonic()
            logger.info(
                "⏱️  BULK delete_entity_graph: %.3fs (%d subjects, %d quads, %d edges deleted)",
                _t1 - _t0, len(subject_uuids), deleted, edge_deleted,
            )

            # Track row changes for auto-ANALYZE.
            #
            # SCHEDULED, NEVER AWAITED (`issues/253`). This block used to acquire
            # an internal connection and `await maybe_analyze(...)` here, under a
            # comment claiming it was "outside transaction" — true only when THIS
            # function opened the transaction. Every caller passing `connection=`
            # still had its write transaction open, so the write's session sat
            # IDLE IN TRANSACTION for the whole ANALYZE. Production ANALYZEs
            # `rdf_quad` and `term` for 60-98 s each while
            # `idle_in_transaction_session_timeout` is 60 s, which cost five
            # confirmed lost writes in one day.
            from .auto_analyze import record_changes, schedule_maybe_analyze
            record_changes(space_id, deleted)
            # This method deletes within ONE graph and has no quad list.
            try:
                from ...cache.count_cache import _count_cache
                _count_cache.invalidate_graph(space_id, str(graph_id))
            except Exception as _e:      # pragma: no cover - defensive
                logger.debug("count cache invalidation skipped: %s", _e)
            # INTERNAL pool, not the request pool (`issues/231`). ANALYZE is
            # deferrable and self-serialising; on the request pool a burst of
            # writers stacks ANALYZE on connections readers need. The pool is
            # chosen inside the scheduler, which also checks the change threshold
            # BEFORE acquiring anything — the old shape paid an acquisition on
            # every write to discover there was nothing to do.
            schedule_maybe_analyze(self._db, space_id,
                                   pg_config=self.postgresql_config)
            return deleted
        except Exception as e:
            from ...kg_impl.kg_backend_utils import (
                DeleteRefused, GuardUnsatisfiable, StaleWrite)
            if isinstance(e, (DeleteRefused, GuardUnsatisfiable, StaleWrite)):
                # Refusals, not failures: the caller reports them as such.
                raise
            logger.error("delete_entity_graph_bulk(%s, %s) failed: %s", space_id, entity_uri, e)
            # RAISE, do not return 0. A count of 0 is a truthful answer to
            # "how many were written" only when nothing was ASKED for; on a
            # failure it is indistinguishable from a no-op, and every caller
            # above has to guess. issues/100 spent two days on six searches
            # that returned nothing because this returned 0 here, a caller
            # discarded it, and the API reported success. The callers already
            # have `except Exception` blocks written for this.
            raise

    async def remove_rdf_quads_batch_bulk(self, space_id: str,
                                           quads: List[tuple],
                                           connection=None,
                                           stats_sink: Optional[list] = None) -> int:
        """Batched quad deletion using executemany.

        Generates all quad UUIDs in Python, resolves datatype IDs once per
        unique datatype, then executes a single ``executemany`` DELETE.
        """
        if not quads:
            return 0
        try:
            import time as _time
            _t0 = _time.monotonic()
            t = self.schema.get_table_names(space_id)

            # Collect unique datatype URIs
            datatype_uris: set = set()
            for _s, _p, _o, _g in quads:
                if isinstance(_o, Literal) and _o.datatype:
                    datatype_uris.add(str(_o.datatype))

            async def _do_bulk(conn):
                from .write_activity import mark_large_write
                await mark_large_write(conn, len(quads))     # plan P1.5
                # Resolve datatypes
                dt_map: dict = {}
                for uri in datatype_uris:
                    row = await conn.fetchrow(
                        f"SELECT datatype_id FROM {t['datatype']} WHERE datatype_uri = $1", uri)
                    if row:
                        dt_map[uri] = row['datatype_id']

                # Build UUID tuples
                delete_rows = []
                for s, p, o, g in quads:
                    s_uuid = _generate_term_uuid(str(s), self._term_type_of(s))
                    p_uuid = _generate_term_uuid(str(p), self._term_type_of(p))
                    g_uuid = _generate_term_uuid(str(g), self._term_type_of(g))

                    o_text = str(o)
                    o_type = self._term_type_of(o)
                    o_lang = o.language if isinstance(o, Literal) else None
                    o_dt = dt_map.get(str(o.datatype)) if isinstance(o, Literal) and o.datatype else None
                    o_uuid = _generate_term_uuid(o_text, o_type, o_lang, o_dt)

                    delete_rows.append((s_uuid, p_uuid, o_uuid, g_uuid))

                # Sync frame_entity — remove before edge rows
                from .sync_frame_slot_table import sync_frame_slot_before_delete
                unique_subjects = list({row[0] for row in delete_rows})
                from .sync_frame_slot_table import sync_frame_slot_before_delete
                await sync_frame_slot_before_delete(
                    conn, space_id, unique_subjects)

                # entity_slot_sort — also before the edge rows
                from .sync_entity_slot_sort import sync_entity_slot_sort_before_delete
                await sync_entity_slot_sort_before_delete(
                    conn, space_id, unique_subjects)

                # Sync edge table — remove edge rows before quads
                from .sync_edge_table import sync_edge_table_before_delete
                edge_deleted = await sync_edge_table_before_delete(
                    conn, space_id, unique_subjects)

                # One queue write for the batch, not one trigger firing per
                # executed row (`issues/291`).
                from ...vectorization.index_sync_trigger import captured_explicitly
                async with captured_explicitly(
                        conn, space_id, {(r[3], r[0]) for r in delete_rows}):
                    await conn.executemany(
                        f"DELETE FROM {t['rdf_quad']} "
                        f"WHERE subject_uuid = $1 AND predicate_uuid = $2 "
                        f"AND object_uuid = $3 AND context_uuid = $4",
                        delete_rows,
                    )

                # entity_prop_sort re-derives from the SURVIVING quads, so unlike
                # every sync above it runs AFTER the delete: removing one value
                # of a multi-valued property moves the stored MIN rather than
                # clearing the row.
                from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                await sync_entity_prop_sort_after_change(
                    conn, space_id, unique_subjects)
                await sync_frame_prop_sort_after_change(
                    conn, space_id, unique_subjects)

                # Stats LAST, and optionally not here at all. The decrement
                # needs only `delete_rows`, never the table, so its old place
                # ahead of the DELETE bought nothing and cost the whole rest of
                # the transaction: `rdf_pred_stats` holds one row per predicate,
                # `vitaltype` and `hasKGGraphURI` are on nearly every quad, and
                # the row stays locked until commit. Measured on the update_quads
                # shape — a remove followed by a full insert in one transaction —
                # the hot row was held for 98.4% of the transaction, against 7.7%
                # for a plain insert, whose sync already sat at the end
                # (issues/115).
                _t1 = _time.monotonic()
                logger.info("⏱️  BULK remove_quads: %.3fs (%d quads, %d edges)",
                            _t1 - _t0, len(delete_rows), edge_deleted)
                return len(delete_rows)

            if connection:
                # The caller owns this transaction, so it owns the retry too.
                count = await _do_bulk(connection)
            else:
                from .deadlock_retry import with_deadlock_retry
                count = await with_deadlock_retry(
                    self._db._pool, _do_bulk,
                    what=f"remove_rdf_quads_batch_bulk({space_id})")

            # Track row changes for auto-ANALYZE.
            #
            # SCHEDULED, NEVER AWAITED (`issues/253`). This block used to acquire
            # an internal connection and `await maybe_analyze(...)` here, under a
            # comment claiming it was "outside transaction" — true only when THIS
            # function opened the transaction. Every caller passing `connection=`
            # still had its write transaction open, so the write's session sat
            # IDLE IN TRANSACTION for the whole ANALYZE. Production ANALYZEs
            # `rdf_quad` and `term` for 60-98 s each while
            # `idle_in_transaction_session_timeout` is 60 s, which cost five
            # confirmed lost writes in one day.
            from .auto_analyze import record_changes, schedule_maybe_analyze
            record_changes(space_id, count)
            self._invalidate_counts_for_quads(space_id, quads)
            # INTERNAL pool, not the request pool (`issues/231`). ANALYZE is
            # deferrable and self-serialising; on the request pool a burst of
            # writers stacks ANALYZE on connections readers need. The pool is
            # chosen inside the scheduler, which also checks the change threshold
            # BEFORE acquiring anything — the old shape paid an acquisition on
            # every write to discover there was nothing to do.
            schedule_maybe_analyze(self._db, space_id,
                                   pg_config=self.postgresql_config)
            return count
        except Exception as e:
            logger.error("remove_rdf_quads_batch_bulk(%s) failed: %s", space_id, e)
            # RAISE, do not return 0. A count of 0 is a truthful answer to
            # "how many were written" only when nothing was ASKED for; on a
            # failure it is indistinguishable from a no-op, and every caller
            # above has to guess. issues/100 spent two days on six searches
            # that returned nothing because this returned 0 here, a caller
            # discarded it, and the API reported success. The callers already
            # have `except Exception` blocks written for this.
            raise

    async def remove_rdf_quads_batch(self, space_id: str,
                                      quads: List[tuple],
                                      connection=None) -> int:
        """Delete these quads and maintain the derived tables.

        With `connection`, everything runs on it, inside the caller's
        transaction: the caller's commit or rollback covers the delete. That
        is what `ObjectsImpl.update_objects_batch` needs ("lock, read, delete,
        insert, in one transaction") and what it used to NOT get — the
        `db_ops` wrapper dropped the transaction and this acquired its own
        connection, so an update committed its delete on its own, before the
        insert (`issues/357`). Without one, it runs in a transaction of its
        own, as before.
        """
        try:
            t = self.schema.get_table_names(space_id)
            removed = 0

            async def _do(conn):
                nonlocal removed
                # Resolve every quad FIRST, so the derived tables can be synced
                # before the quads they are derived from disappear.
                delete_rows = []
                for s, p, o, g in quads:
                    s_uuid = _generate_term_uuid(str(s), self._term_type_of(s))
                    p_uuid = _generate_term_uuid(str(p), self._term_type_of(p))
                    g_uuid = _generate_term_uuid(str(g), self._term_type_of(g))

                    # For the object, extract lang/datatype_id just like _ensure_term
                    o_text = str(o)
                    o_type = self._term_type_of(o)
                    o_lang = None
                    o_datatype_id = None
                    if isinstance(o, Literal):
                        o_lang = o.language
                        if o.datatype:
                            o_datatype_id = await self._resolve_datatype_id(
                                conn, t, str(o.datatype))
                    o_uuid = _generate_term_uuid(o_text, o_type, o_lang, o_datatype_id)
                    delete_rows.append((s_uuid, p_uuid, o_uuid, g_uuid))

                # Maintain the derived tables. This path used to delete quads and
                # maintain NOTHING, while remove_rdf_quads_batch_bulk beside it
                # maintained all three — and this one is live product surface
                # (triples_endpoint, files_impl, objects_impl). Every delete
                # through it left an edge row whose defining quads were gone:
                # the issues/064 orphan class, on a path that pass never covered
                # because it was scoped to execute_sparql_update and CLEAR/DROP.
                #
                # ORDER MATTERS and is copied from the bulk path, not invented:
                # frame_entity is derived from edge so it goes first, edge next,
                # and both must run BEFORE the quads are deleted because the
                # sync helpers read those quads to work out what to remove.
                # Stats decrement before the delete for the same reason.
                unique_subjects = list({row[0] for row in delete_rows})
                from .sync_frame_slot_table import sync_frame_slot_before_delete
                await sync_frame_slot_before_delete(
                    conn, space_id, unique_subjects)
                from .sync_entity_slot_sort import sync_entity_slot_sort_before_delete
                await sync_entity_slot_sort_before_delete(
                    conn, space_id, unique_subjects)
                from .sync_edge_table import sync_edge_table_before_delete
                await sync_edge_table_before_delete(
                    conn, space_id, unique_subjects)

                for s_uuid, p_uuid, o_uuid, g_uuid in delete_rows:
                    result = await conn.execute(
                        f"DELETE FROM {t['rdf_quad']} "
                        f"WHERE subject_uuid = $1 AND predicate_uuid = $2 "
                        f"AND object_uuid = $3 AND context_uuid = $4",
                        s_uuid, p_uuid, o_uuid, g_uuid,
                    )
                    if 'DELETE 1' in result:
                        removed += 1

                # entity_prop_sort re-derives from the SURVIVING quads, so unlike
                # every sync above it runs AFTER the delete: removing one value
                # of a multi-valued property moves the stored MIN rather than
                # clearing the row.
                from .sync_entity_prop_sort import sync_entity_prop_sort_after_change
                from .sync_frame_prop_sort import sync_frame_prop_sort_after_change
                await sync_entity_prop_sort_after_change(
                    conn, space_id, unique_subjects)
                await sync_frame_prop_sort_after_change(
                    conn, space_id, unique_subjects)
            if connection is not None:
                await _do(connection)
            else:
                async with self._db._pool.acquire() as conn:
                    # Atomic: run the multi-statement delete loop in one
                    # transaction so a raise mid-loop rolls back cleanly rather
                    # than leaving the pooled connection in an aborted state
                    # (issue 019 hardening).
                    async with conn.transaction():
                        await _do(conn)
            self._invalidate_counts_for_quads(space_id, quads)
            return removed
        except Exception as e:
            logger.error("remove_rdf_quads_batch(%s) failed: %s", space_id, e)
            # RAISE, do not return 0. A count of 0 is a truthful answer to
            # "how many were written" only when nothing was ASKED for; on a
            # failure it is indistinguishable from a no-op, and every caller
            # above has to guess. issues/100 spent two days on six searches
            # that returned nothing because this returned 0 here, a caller
            # discarded it, and the API reported success. The callers already
            # have `except Exception` blocks written for this.
            raise

    async def quads(self, space_id: str, quad_pattern: tuple,
                    context: Optional[Any] = None):
        t = self.schema.get_table_names(space_id)
        s, p, o, g = quad_pattern

        where = []
        params = []
        idx = 0

        for val, col in [(s, 'subject_uuid'), (p, 'predicate_uuid'),
                         (o, 'object_uuid'), (g, 'context_uuid')]:
            if val is not None:
                idx += 1
                term_type = self._infer_rdflib_type(val) if col != 'context_uuid' else 'U'
                where.append(f"q.{col} = ${idx}")
                params.append(_generate_term_uuid(str(val), term_type))

        where_sql = " AND ".join(where) if where else "TRUE"

        sql = (
            f"SELECT ts.term_text AS s, tp.term_text AS p, "
            f"to2.term_text AS o, tg.term_text AS g "
            f"FROM {t['rdf_quad']} q "
            f"JOIN {t['term']} ts ON q.subject_uuid = ts.term_uuid "
            f"JOIN {t['term']} tp ON q.predicate_uuid = tp.term_uuid "
            f"JOIN {t['term']} to2 ON q.object_uuid = to2.term_uuid "
            f"JOIN {t['term']} tg ON q.context_uuid = tg.term_uuid "
            f"WHERE {where_sql}"
        )

        async with self._db._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            for row in rows:
                yield (row['s'], row['p'], row['o'], row['g'])

    # ==================================================================
    # Namespace management (minimal — stored as terms)
    # ==================================================================

    async def add_namespace(self, space_id: str, prefix: str,
                            namespace_uri: str) -> Optional[int]:
        return None  # Namespaces not tracked in this backend

    async def get_namespace_uri(self, space_id: str, prefix: str) -> Optional[str]:
        return None

    async def list_namespaces(self, space_id: str) -> List[Dict[str, Any]]:
        return []

    # ==================================================================
    # SPARQL execution (V2 pipeline)
    # ==================================================================

    def get_sparql_impl(self, space_id: str):
        """Return self — this backend implements SparqlBackendInterface."""
        return self

    async def execute_sparql_query(self, space_id: str, query: str,
                                    **kwargs) -> Dict[str, Any]:
        """Execute a SPARQL query via the V2 pipeline.

        Returns SPARQL JSON Results format compatible with GraphObjectRetriever:
            {
                'results': {'bindings': [
                    {'?var': {'type': 'uri'|'literal', 'value': '...', ...}, ...}
                ]},
                'ok': True
            }
        """
        # KEPT OUTSIDE THE `try` (`issues/259`), for the reason the write path
        # gives for its own phase marks (`issues/253`): the queries this has to
        # explain END IN AN EXCEPTION, so what is known about them must survive
        # into the `except`. A cancelled statement used to leave the space name
        # and nothing else.
        import time as _time
        t0 = _time.monotonic()
        _stage = "compile"
        _marks: Dict[str, float] = {}
        sql: Optional[str] = None
        gen = None
        try:
            from ..jena_sparql.jena_ast_mapper import map_compile_response
            from .generator import generate_sql

            client = self._get_sidecar_client()
            raw = await _compile_cache.compile(query, client)
            t_sidecar = _time.monotonic()
            _marks["sidecar"] = t_sidecar
            _stage = "acquire"

            cr = map_compile_response(raw)
            if not cr.ok:
                return {'results': {'bindings': []}, 'success': False, 'error': cr.error}

            t_pre_acquire = _time.monotonic()
            # A caller may supply the connection so a read can be made atomic
            # with the write that follows it (`issues/175` class 2). Reading on a
            # separate connection is why frame ownership can be validated and
            # then acted on from a snapshot the write no longer agrees with.
            # `conn=None` acquires as before, so nothing that does not opt in
            # changes.
            async with write_conn(self._db._pool, kwargs.get('conn')) as conn:
                t_acquired = _time.monotonic()
                _marks["acquire"] = t_acquired
                _stage = "generate"
                # The planner-extension switch (`planner_ext`): off by default,
                # and then this is False and generation is today's, exactly.
                from . import planner_ext as _pext
                _ext = (await _pext.detect(conn, self._db._pool)
                        if _pext.MODE != "off" else False)
                gen = await generate_sql(
                    cr, space_id, conn=conn,
                    multi_vector_config=kwargs.get('multi_vector_config'),
                    planner_ext=_ext,
                )
                # A plan that relies on a stored pattern verdict must run in a
                # snapshot where the space is unchanged since the verdict
                # (`pattern_verdict`), which takes a REPEATABLE READ
                # transaction of our own. Inside a caller's transaction there
                # is none to be had: plan again without verdicts.
                if gen.ok and (getattr(gen, 'verdict_guard', None)
                               or getattr(gen, 'edge_types_guard', None)) \
                        and conn.is_in_transaction():
                    gen = await generate_sql(
                        cr, space_id, conn=conn,
                        multi_vector_config=kwargs.get('multi_vector_config'),
                        planner_ext=_ext, planner_verdicts=False)
                if not gen.ok:
                    # Only `cr.ok` was checked, so a REFUSED generation fell
                    # through with sql=None and the caller received an ordinary
                    # empty result set — a refusal indistinguishable from "no
                    # matches", which is strictly worse than the cost it
                    # avoided. Observed end to end: the generator logged
                    # "refused: CONTAINS(?o, 'XQ') cannot be served" while the
                    # API answered 200 with 0 bindings and no message.
                    logger.warning("SPARQL generation failed: %s", gen.error)
                    return {'results': {'bindings': []}, 'success': False,
                            'error': gen.error}
                var_map = gen.var_map or {}
                t_gen = _time.monotonic()
                _marks["generate"] = t_gen
                _stage = "resolve"

                async def _prepare(gen):
                    sql = gen.sql
                    # Resolve vector placeholders (vg:vectorSimilarity)
                    if gen.vector_requests:
                        from .vg_resolve import resolve_vector_requests
                        sql = await resolve_vector_requests(
                            sql, gen.vector_requests, space_id, conn)

                    # Resolve fuzzy placeholders (vg:fuzzyMatch)
                    if gen.fuzzy_requests:
                        from .vg_resolve import resolve_fuzzy_requests
                        sql = await resolve_fuzzy_requests(
                            sql, gen.fuzzy_requests, space_id, conn)

                    if 'ORDER BY' in query.upper() and 'MIN' in query.upper():
                        logger.info("DEBUG multi-value sort SQL:\n%s", sql)

                    # ASK only needs to know whether any row matches. The generator
                    # does not specialise on query_type, so without this the query
                    # materialises every matching row to answer a yes/no question.
                    # SPARQL forbids solution modifiers on ASK, so there is no
                    # LIMIT/OFFSET/ORDER BY in the inner SQL to disturb.
                    if cr.meta.query_type == 'ASK':
                        sql = f"SELECT EXISTS (SELECT 1 FROM ({sql}) _ask_sub) AS _ask_result"
                    # The advice comment must LEAD the statement: the extension reads
                    # it from the start of the query text.
                    if getattr(gen, 'plan_advice', None):
                        sql = gen.plan_advice + "\n" + sql
                    return sql

                async def _execute(gen, sql):
                    if gen.needs_ordered_scan:
                        # This plan is O(page) only while PostgreSQL drives it from
                        # an ordered scan that stops at the LIMIT. Its cost model
                        # prorates that scan's total by the LIMIT assuming matching
                        # rows are spread uniformly, which for a 96%-selective
                        # criterion is wrong by nearly the whole scan — so above a
                        # data-dependent row count it switches to a blocking Sort
                        # and probes every candidate. Measured 48s for a 100-row
                        # page against 2ms for 50, and 51-130s for a capped count.
                        #
                        # enable_sort is a discouragement, not a prohibition: if a
                        # sort is genuinely the only way to plan the query, the
                        # planner still uses one. So this cannot make the statement
                        # unplannable — it only removes the cheap-looking blocking
                        # alternative. SET LOCAL keeps it to this transaction.
                        #
                        # A GUC rather than pg_hint_plan because the hint that
                        # would fix the cause — Rows(), correcting the estimate —
                        # does not apply here: the EXISTS runs as a SubPlan filter,
                        # with no join relation to correct. See issues/047.
                        async with conn.transaction():
                            await _apply_read_fence(conn)
                            await conn.execute("SET LOCAL enable_sort = off")
                            await _apply_join_order(conn, gen)
                            await _apply_work_mem(conn, gen)
                            await _apply_vector_scan(conn, gen)
                            await _apply_planner_advice(conn, gen)
                            rows = await conn.fetch(sql)
                    else:
                        # Same transaction wrapper purely so `SET LOCAL` scopes to
                        # this statement and cannot leak onto the pooled connection.
                        async with conn.transaction():
                            await _apply_read_fence(conn)
                            await _apply_join_order(conn, gen)
                            await _apply_work_mem(conn, gen)
                            await _apply_vector_scan(conn, gen)
                            await _apply_planner_advice(conn, gen)
                            rows = await conn.fetch(sql)
                    return rows

                sql = await _prepare(gen)
                _stage = "execute"
                rows = None
                if getattr(gen, 'verdict_guard', None) or getattr(gen, 'edge_types_guard', None):
                    # The guard and the query in ONE snapshot: a write that
                    # lands between them is either visible to both or to
                    # neither. Read only, so it can never fail to serialise.
                    from .pattern_verdict import guard_holds
                    from .sync_edge_table import edge_types_marked

                    async def _guards_hold():
                        vg = getattr(gen, 'verdict_guard', None)
                        eg = getattr(gen, 'edge_types_guard', None)
                        if vg and not await guard_holds(conn, vg[0], vg[1:]):
                            return False
                        if eg:
                            ok, at = await edge_types_marked(conn, eg[0])
                            if not ok or at != eg[1]:
                                return False
                        return True
                    async with conn.transaction(isolation='repeatable_read', readonly=True):
                        if await _guards_hold():
                            await _apply_read_fence(conn)
                            await _apply_join_order(conn, gen)
                            await _apply_work_mem(conn, gen)
                            await _apply_vector_scan(conn, gen)
                            await _apply_planner_advice(conn, gen)
                            rows = await conn.fetch(sql)
                    if rows is None:
                        # The space changed since the verdict: plan again without it.
                        logger.info("pattern verdict out of date for %s; planning without", space_id)
                        gen = await generate_sql(
                            cr, space_id, conn=conn,
                            multi_vector_config=kwargs.get('multi_vector_config'),
                            planner_ext=_ext, planner_verdicts=False)
                        if not gen.ok:
                            return {'results': {'bindings': []}, 'success': False,
                                    'error': gen.error}
                        var_map = gen.var_map or {}
                        sql = await _prepare(gen)
                if rows is None:
                    rows = await _execute(gen, sql)
                t_exec = _time.monotonic()
                _marks["execute"] = t_exec
                _stage = "convert"
                result_rows = [dict(r) for r in rows]

            t_convert_rows = _time.monotonic()

            # Convert V2 flat rows → SPARQL JSON bindings
            bindings = self._rows_to_sparql_bindings(result_rows, var_map)
            t_bindings = _time.monotonic()

            # Count JOINs in generated SQL as complexity indicator
            join_count = sql.upper().count(' JOIN ')
            sql_len = len(sql)

            # Compute once, then both log and return. These used to exist only
            # inside the log call, so the one breakdown that explains a slow
            # query was unreachable to the caller that experienced it.
            timing = {
                'acquire_ms': round((t_acquired - t_pre_acquire) * 1000, 2),
                'sidecar_ms': round((t_sidecar - t0) * 1000, 2),
                'gen_ms': round((t_gen - t_acquired) * 1000, 2),
                'exec_ms': round((t_exec - t_gen) * 1000, 2),
                'rows_to_dict_ms': round((t_convert_rows - t_exec) * 1000, 2),
                'bindings_ms': round((t_bindings - t_convert_rows) * 1000, 2),
                'total_ms': round((t_bindings - t0) * 1000, 2),
                'rows': len(rows),
                'joins': join_count,
                'sql_chars': sql_len,
            }
            # WARNING, and self-sufficient. Production does not run at INFO,
            # so the breakdown below is invisible exactly where a slow query
            # matters; this carries the SPARQL, the plan decisions and the
            # timing split so the query can be analysed without the machine.
            try:
                from .plan_shape import schedule_slow_query_report
                # SCHEDULED, not awaited. The response is already computed, so
                # the diagnostic — including the `EXPLAIN ANALYZE` it runs —
                # costs the caller nothing; the cost moves from user latency to
                # server capacity. It takes its own connection: the request's
                # was released when the `async with` above closed, and a
                # diagnostic must never borrow or hold the one serving a
                # request.
                schedule_slow_query_report(
                    space_id=space_id, sparql=query, sql=sql, timing=timing,
                    plan_decisions=getattr(gen, 'plan_decisions', None),
                    rows_returned=len(rows))
            except Exception:
                pass

            logger.info(
                "SPARQL pipeline [%s]: acquire=%.0fms sidecar=%.0fms gen=%.0fms exec=%.0fms "
                "rows→dict=%.0fms bindings=%.0fms total=%.0fms "
                "(%d rows, %d joins, %d chars SQL)",
                space_id,
                timing['acquire_ms'],
                timing['sidecar_ms'],
                timing['gen_ms'],
                timing['exec_ms'],
                timing['rows_to_dict_ms'],
                timing['bindings_ms'],
                timing['total_ms'],
                timing['rows'],
                timing['joins'],
                timing['sql_chars'],
            )
            logger.debug("Generated SQL [%s]:\n%s", space_id, sql)

            result = {
                'results': {'bindings': bindings},
                'success': True,
                'sql': sql,
                'query_type': cr.meta.query_type,
                'timing': timing,
            }

            # ASK answers from the EXISTS wrapper above, not from the bindings
            # (which carry no meaningful variables once wrapped). Callers read
            # result['boolean'].
            if cr.meta.query_type == 'ASK':
                result['boolean'] = bool(result_rows[0]['_ask_result']) if result_rows else False
                result['results'] = {'bindings': []}

            # CONSTRUCT returns a graph, not the WHERE-pattern bindings. The
            # template was parsed all along and then dropped one layer short of
            # use (issue 025); instantiate it here, where the solutions are.
            elif cr.meta.query_type == 'CONSTRUCT':
                from .construct import instantiate_construct
                result['triples'] = instantiate_construct(
                    cr.meta.construct_template, bindings)
                result['results'] = {'bindings': []}

            # DESCRIBE resolves its targets from constants and from variables
            # the WHERE clause bound, then returns each target's triples.
            elif cr.meta.query_type == 'DESCRIBE':
                from .construct import describe_targets
                targets = describe_targets(cr.meta.describe_nodes, bindings)
                result['triples'] = await self._describe_triples(space_id, targets)
                result['results'] = {'bindings': []}

            return result

        except Exception as e:
            logger.error("execute_sparql_query(%s) failed: %s", space_id, e)
            # `timed_out` survives the flattening to a string. Callers decide the
            # HTTP status from it: a timeout is a domain outcome, an outage is not.
            from ...utils.db_retry import is_query_timeout
            timed_out = is_query_timeout(e)
            # WHAT IT WAS, not only that it failed (`issues/259`): the SPARQL,
            # the generated SQL if it got that far, the plan decisions with
            # their `stage_ms`, and how long each completed phase took.
            try:
                from .plan_shape import report_failed_query
                _now = _time.monotonic()
                _timing: Dict[str, Any] = {
                    "failed_after_ms": round((_now - t0) * 1000, 2)}
                _prev = t0
                for _name in ("sidecar", "acquire", "generate", "execute"):
                    if _name in _marks:
                        _timing[f"{_name}_ms"] = round((_marks[_name] - _prev) * 1000, 2)
                        _prev = _marks[_name]
                _timing[f"{_stage}_ms_until_failure"] = round((_now - _prev) * 1000, 2)
                report_failed_query(
                    space_id=space_id, sparql=query, sql=sql, timing=_timing,
                    stage=_stage, error=e, timed_out=timed_out,
                    plan_decisions=getattr(gen, 'plan_decisions', None))
            except Exception:
                pass
            return {'results': {'bindings': []}, 'success': False, 'error': str(e),
                    'timed_out': timed_out}

    async def _describe_triples(self, space_id: str,
                                targets: List[str]) -> List[Dict[str, Any]]:
        """Triples describing each target URI.

        **Description strategy (SPARQL leaves this implementation-defined,
        §16.4):** every triple in the space with the target as its *subject* —
        a forward concise bounded description, without recursive blank-node
        expansion. Chosen because it is predictable and bounded; a symmetric
        or recursive CBD can return unboundedly more of the graph for a
        well-connected node.

        Runs as one VALUES-constrained SELECT rather than a query per target.
        """
        if not targets:
            return []

        # These URIs come from the query and from term rows, so they are not
        # arbitrary user text — but an IRI cannot contain these characters, so
        # anything carrying one is malformed and is dropped rather than
        # interpolated (mirrors segment_deletion._is_safe_uri).
        illegal = set('<>"{}|^`\\ \t\n\r')
        safe = [u for u in targets if u and not (illegal & set(u))]
        if len(safe) != len(targets):
            logger.warning(
                "DESCRIBE: dropped %d target(s) that cannot be safely "
                "interpolated into a query", len(targets) - len(safe))
        if not safe:
            return []

        values = " ".join(f"<{u}>" for u in safe)
        # NO `GRAPH ?g` wrapper. It used to be here to mean "look in every
        # graph", and that stopped being what it means: SPARQL's `GRAPH ?g`
        # ranges over the NAMED graphs, and since
        # `named_graph_semantics` §4.2 the default graph is correctly excluded
        # from them. Data written without a graph clause -- `INSERT DATA { ... }`
        # with no GRAPH, which is the ordinary case -- lands in the default
        # graph, so a DESCRIBE of it returned an empty graph.
        #
        # Unwrapped, the pattern reads the whole dataset (§3), which is what a
        # description is supposed to cover. Caught by `tests/api`, and only
        # because the test container was rebuilt: the in-process suites do not
        # exercise this path.
        sparql = f"SELECT ?s ?p ?o WHERE {{ VALUES ?s {{ {values} }} ?s ?p ?o . }}"
        sub = await self.execute_sparql_query(space_id, sparql)
        triples: List[Dict[str, Any]] = []
        seen = set()
        for b in sub.get('results', {}).get('bindings', []):
            s, p, o = b.get('s'), b.get('p'), b.get('o')
            if not (s and p and o):
                continue
            key = (s.get('value'), p.get('value'), o.get('value'),
                   o.get('type'), o.get('xml:lang'), o.get('datatype'))
            if key in seen:
                continue
            seen.add(key)
            triples.append({'subject': s, 'predicate': p, 'object': o})
        return triples

    @staticmethod
    def _rows_to_sparql_bindings(
        rows: List[Dict[str, Any]],
        var_map: Dict[str, str],
    ) -> List[Dict[str, Dict[str, Any]]]:
        """Convert V2 pipeline result rows to SPARQL JSON bindings.

        Each V2 row has columns like ``v0``, ``v0__type``, ``v0__lang``,
        ``v0__datatype``.  ``var_map`` maps ``v0 → s`` (SPARQL name).
        Output is a list of binding dicts::

            [{'s': {'type': 'uri', 'value': 'http://...'}, ...}, ...]
        """
        # var_map: {opaque_sql_name: sparql_name}  e.g. {'v0': 's', 'v1': 'p'}
        bindings: List[Dict[str, Dict[str, Any]]] = []
        type_map = {'U': 'uri', 'L': 'literal', 'B': 'bnode', 'G': 'uri'}

        for row in rows:
            binding: Dict[str, Dict[str, Any]] = {}
            for sql_name, sparql_name in var_map.items():
                val = row.get(sql_name)
                if val is None:
                    continue

                term_type = row.get(f'{sql_name}__type', 'L')
                datatype = row.get(f'{sql_name}__datatype')
                entry: Dict[str, Any] = {
                    'type': type_map.get(term_type, 'literal'),
                    'value': _lexical_form(val, datatype),
                }

                lang = row.get(f'{sql_name}__lang')
                if lang:
                    entry['xml:lang'] = lang

                if datatype and term_type == 'L':
                    entry['datatype'] = str(datatype)

                binding[sparql_name] = entry

            bindings.append(binding)

        return bindings

    async def query_quads(self, space_id: str, sparql_query: str) -> List[Dict[str, Any]]:
        """Execute a SPARQL SELECT and return SPARQL JSON bindings.

        Compatible with the archived backend's query_quads — the triples
        endpoint expects a list of binding dicts, e.g.
        ``[{'s': {'type': 'uri', 'value': '...'}, ...}, ...]``.
        """
        result = await self.execute_sparql_query(space_id, sparql_query)
        # A failure here returns bindings=[] with success=False. Returning that
        # empty list unqualified is what let an outage read as "no triples"
        # (`issues/082`) — the caller gets a list either way and cannot tell.
        if isinstance(result, dict) and result.get('success') is False:
            raise RuntimeError(
                f"query_quads({space_id}) failed: "
                f"{result.get('error') or 'backend reported failure'}")
        return result.get('results', {}).get('bindings', [])

    async def execute_sparql_update(self, space_id: str, update: str,
                                     **kwargs) -> bool:
        """Execute a SPARQL update via the V2 pipeline. True on success."""
        ok, _reason = await self.execute_sparql_update_detailed(
            space_id, update, **kwargs)
        return ok

    async def execute_sparql_update_detailed(self, space_id: str, update: str,
                                             **kwargs) -> Tuple[bool, Optional[str]]:
        """Execute a SPARQL update; return `(ok, reason)`.

        `reason` says why a failed update failed, so the endpoints can report
        it instead of "Update operation returned false" (`issues/376` item 10).
        It is None on success.
        """
        try:
            from ..jena_sparql.jena_ast_mapper import map_compile_response
            from .generator import generate_sql

            client = self._get_sidecar_client()
            raw = await _compile_cache.compile(update, client)

            cr = map_compile_response(raw)
            if not cr.ok:
                logger.error("SPARQL update compile error: %s", cr.error)
                return False, f"SPARQL update compile error: {cr.error}"

            # A caller may supply the connection so this write joins their unit
            # of work (`issues/175` class 2). The three transactions below then
            # nest as SAVEPOINTs, which preserves what each was written for while
            # the commit boundary moves to the caller — the semantics decided in
            # issues/175 rather than inherited by accident.
            async with write_conn(self._db._pool, kwargs.get('conn')) as conn:
                gen = await generate_sql(cr, space_id, conn=conn)
                if not gen.ok:
                    # `if sql:` treated a refused generation as nothing to do
                    # and fell through to the success return — a write that
                    # never happened, reported as one (issues/105).
                    logger.error("SPARQL update generation failed: %s", gen.error)
                    return False, f"SPARQL update not supported: {gen.error}"
                sql = gen.sql
                if sql:
                    # SERIALISE AGAINST ENTITY AND FRAME WRITES FIRST
                    # (`issues/174` item 5).
                    #
                    # Taken inside the same transaction as the write, because
                    # pg_advisory_xact_lock releases at commit — a lock acquired
                    # anywhere else would be gone before it mattered. And taken
                    # BEFORE the generated SQL runs, so the update cannot
                    # interleave with an entity upsert or entity-graph delete
                    # holding the same grouping.
                    #
                    # Best-effort by construction: a failure here means the
                    # update runs unserialised, exactly as it did before this
                    # existed, rather than failing a write that would otherwise
                    # have succeeded. It is logged at WARNING rather than
                    # swallowed, because "ran without the lock" is the condition
                    # that produced the corruption in the first place.
                    # Atomic write: run the generated (multi-statement) update
                    # inside an explicit transaction so that if ANY statement
                    # raises (e.g. a duplicate-key under concurrency), the whole
                    # batch rolls back cleanly and the pooled connection is
                    # returned in a clean state — never left in an aborted
                    # implicit transaction that stalls conn.reset() and bleeds
                    # the pool (issue 019 defense-in-depth).
                    async with conn.transaction():
                        # THE LOCK MUST BE IN THIS TRANSACTION, not before it.
                        # pg_advisory_xact_lock releases when its transaction
                        # ends, so acquiring it in a separate block would drop
                        # every lock before the write it was meant to protect —
                        # a mistake that reads as correct and serialises nothing.
                        #
                        # Best-effort: a failure here leaves the update running
                        # unserialised, exactly as it did before this existed,
                        # rather than failing a write that would have succeeded.
                        # Logged at WARNING and not swallowed, because "ran
                        # without the lock" is the condition that produced the
                        # corruption this fixes.
                        #
                        # INSIDE A SAVEPOINT, and that is what makes the fallback
                        # real rather than notional. A `lock_timeout` is a
                        # SERVER-side error: it aborts the whole transaction, so
                        # the `conn.execute(sql)` below raised
                        # InFailedSQLTransactionError and the write failed anyway
                        # — the one outcome this except clause exists to avoid.
                        # Observed in production during the v0.0.60 rollout, when
                        # an update contended with the draining generation.
                        #
                        # A nested `conn.transaction()` is a SAVEPOINT in asyncpg.
                        # Rolling back to it discards the failed acquisition and
                        # leaves the transaction usable; releasing it KEEPS any
                        # locks taken, because an advisory xact lock lives until
                        # the transaction ends, not the savepoint. Both verified
                        # against PostgreSQL before relying on them.
                        try:
                            from .update_lock import acquire_update_locks
                            _sp = conn.transaction()
                            await _sp.start()
                            try:
                                _locked = await acquire_update_locks(
                                    conn, space_id, gen.update_lock_plans)
                            except Exception:
                                await _sp.rollback()
                                raise
                            else:
                                await _sp.commit()
                            if _locked:
                                logger.debug(
                                    "sparql update: locked %d grouping(s) in %s",
                                    len(_locked), space_id)
                        except Exception as _le:
                            logger.warning(
                                "sparql update: could not acquire grouping locks "
                                "for %s (%s) — proceeding UNSERIALISED against "
                                "concurrent entity and frame writes (issues/174)",
                                space_id, _le)
                        # A WHERE walk may check type sets by hashed membership,
                        # which needs the work_mem the generator asked for, or
                        # PostgreSQL rescans each set per row (`issues/293`).
                        await _apply_work_mem(conn, gen)
                        # An edge vitaltype this update may change is synced
                        # only after it: unmark the space IN this transaction,
                        # so no query sees the new quads with the old column.
                        if _may_change_an_edge_vitaltype(cr.update_ops):
                            from .sync_edge_table import dirty_edge_types
                            await dirty_edge_types(conn, space_id)
                        await conn.execute(sql)
                        # The edge table for what the update names, IN its
                        # transaction (`issues/293`): every concrete subject's
                        # row added, retyped or removed, and a named
                        # CLEAR/DROP graph's rows gone, as object writes do.
                        # Then `edge_type_uuid` is exact at commit for these,
                        # and only a WHERE-bound vitaltype change dirties the
                        # space. The best-effort sync below stays (idempotent)
                        # for the other derived tables.
                        from .sync_edge_table import (
                            cleanup_orphan_edges_for_subjects as _orph,
                            delete_edges_for_context as _del_ctx,
                            sync_edge_table_after_insert as _ins)
                        _subj = [_generate_term_uuid(u, 'U')
                                 for u in _concrete_subjects_from_update_ops(cr.update_ops)]
                        if _subj:
                            await _orph(conn, space_id, _subj)
                            await _ins(conn, space_id, _subj)
                        from ...document.segmentation_job_manager import (
                            delete_jobs_for_graph as _del_jobs)
                        for _g in _cleared_graphs_from_update_ops(cr.update_ops):
                            await _del_ctx(conn, space_id, _generate_term_uuid(_g, 'U'))
                            await _del_jobs(conn, space_id, _g)

                    # Keep {space}_edge in sync — this write path bypasses the
                    # bulk sync. For every concrete subject the update touched:
                    # add edges completed by inserts, and remove edges broken by
                    # deletes. Subjects bound only by a WHERE clause (variables)
                    # can't be enumerated here; those are covered by the
                    # background edge self-heal (MaintenanceJob._run_edge_integrity).
                    # This is best-effort: run it in its OWN transaction inside
                    # the try/except so a sync failure rolls back cleanly (leaving
                    # the committed quads intact) instead of poisoning the pooled
                    # connection. Background self-heal reconciles anything skipped.
                    try:
                        # CLEAR / DROP name no subjects, so the per-subject
                        # hooks below never fire for them and every edge row of
                        # the dropped graph is left orphaned — quads gone, edge
                        # rows answering traversals with edges to nowhere
                        # (issues/064). Handled by context instead.
                        for g_uri in _cleared_graphs_from_update_ops(cr.update_ops):
                            from .sync_edge_table import delete_edges_for_context
                            from .sync_frame_slot_table import (
                                delete_frame_slot_for_context)
                            from .sync_entity_slot_sort import (
                                delete_entity_slot_sort_for_context)
                            from .sync_entity_prop_sort import (
                                delete_entity_prop_sort_for_context)
                            from .sync_frame_prop_sort import (
                                delete_frame_prop_sort_for_context)
                            ctx_uuid = _generate_term_uuid(g_uri, 'U')
                            async with conn.transaction():
                                # frame_slot first: it is derived FROM the
                                # edge table, so clearing edges first would
                                # leave it unable to describe what it lost.
                                #
                                # This named `frame_entity` until `issues/183`
                                # retired that table. The call kept resolving —
                                # the module still exists — so DROP GRAPH
                                # silently cleared nothing and 14 rows survived
                                # a dropped graph, describing frames that no
                                # longer exist.
                                await delete_frame_slot_for_context(
                                    conn, space_id, ctx_uuid)
                                # entity_slot_sort, same reason, same order.
                                await delete_entity_slot_sort_for_context(
                                    conn, space_id, ctx_uuid)
                                # entity_prop_sort names no subjects on a
                                # CLEAR/DROP either, so the per-subject hook
                                # below never fires for them (issues/064).
                                await delete_entity_prop_sort_for_context(
                                    conn, space_id, ctx_uuid)
                                await delete_frame_prop_sort_for_context(
                                    conn, space_id, ctx_uuid)
                                await delete_edges_for_context(
                                    conn, space_id, ctx_uuid)

                        subj_uris = _concrete_subjects_from_update_ops(cr.update_ops)
                        if subj_uris:
                            from .sync_edge_table import (
                                sync_edge_table_after_insert,
                                cleanup_orphan_edges_for_subjects,
                            )
                            subj_uuids = [_generate_term_uuid(u, 'U') for u in subj_uris]
                            # `frame_slot` is derived from the edge table —
                            # reconcile the touched frames: drop then re-derive
                            # so a frame that gained or lost an entity slot is
                            # corrected. WHERE-bound subjects are covered by the
                            # background self-heal.
                            #
                            # The `sync_frame_entity_table` import that stood
                            # here was DEAD — the calls below already use the
                            # `frame_slot` functions. It is exactly that kind of
                            # leftover that let the DROP GRAPH path keep
                            # resolving against a retired module and silently
                            # clear nothing (`issues/183`).
                            # entity_slot_sort reconciles the same way — drop
                            # then re-derive — so a slot whose VALUE was
                            # repointed gets a corrected row. Insert-only would
                            # hit ON CONFLICT DO NOTHING and keep the old value
                            # with no change in row count for a drift check to
                            # notice.
                            from .sync_entity_slot_sort import (
                                sync_entity_slot_sort_after_edge_insert,
                            )
                            # entity_prop_sort reconciles the same way, and its
                            # single entry point already drops before it
                            # re-derives — which on this path is the only thing
                            # correcting a property whose value was repointed.
                            from .sync_entity_prop_sort import (
                                sync_entity_prop_sort_after_change,
                            )
                            from .sync_frame_prop_sort import (
                                sync_frame_prop_sort_after_change,
                            )
                            async with conn.transaction():
                                await sync_edge_table_after_insert(conn, space_id, subj_uuids)
                                await cleanup_orphan_edges_for_subjects(conn, space_id, subj_uuids)
                                from .sync_frame_slot_table import (
                                    sync_frame_slot_before_delete as _fs_del,
                                    sync_frame_slot_after_edge_insert as _fs_ins)
                                await _fs_del(conn, space_id, subj_uuids)
                                await _fs_ins(conn, space_id, subj_uuids)
                                # Deletes internally before re-deriving.
                                await sync_entity_slot_sort_after_edge_insert(
                                    conn, space_id, subj_uuids)
                                await sync_entity_prop_sort_after_change(
                                    conn, space_id, subj_uuids)
                                await sync_frame_prop_sort_after_change(
                                    conn, space_id, subj_uuids)

                        # Subjects bound by a WHERE clause could not be
                        # enumerated above, so nothing removed the edge rows
                        # their deletion orphaned. This used to be deferred to
                        # the background self-heal, which is a backfill and only
                        # ADDS — so those rows survived indefinitely, answering
                        # traversals with edges to nowhere (issues/064).
                        #
                        # Referential sweep, bounded, and only for updates that
                        # actually deferred something: the anti-join is real
                        # work and the all-concrete case is the common one.
                        # rdf_stats is NOT touched here any more. This used to
                        # call `resync_stats_for_predicates` for the predicates
                        # an update named, and its reason was explicit: "nothing
                        # else repairs them — the maintenance job prunes stats
                        # and never resyncs". That premise is gone.
                        # `recompute_stats_tables` rebuilds the whole table on a
                        # per-space schedule (`issues/142`), so the repair this
                        # stood in for now happens on its own.
                        #
                        # Removing it is not just tidying. It was a SECOND
                        # WRITER, and it wrote a different table: per-predicate
                        # DELETE + INSERT under the old `<= STATS_MAX_ROW_COUNT`
                        # rule, so an update could silently drop exactly the
                        # large pairs the recompute exists to keep. It also
                        # deadlocked against itself — two updates touching the
                        # same predicates in different orders, observed as
                        # `DELETE FROM …_rdf_stats WHERE predicate_uuid = $1`
                        # against the matching INSERT (the issues/152 shape, one
                        # table over).
                        if _has_where_bound_delete(cr.update_ops):
                            from .sync_edge_table import mark_sweep_needed
                            mark_sweep_needed(space_id)

                        # WHERE-bound deletes name no subjects, so the bounded
                        # per-subject cleanup above cannot reach them. The
                        # referential sweep that does is NOT run here: it is
                        # O(edge table), measured at 181,212 ms over 4.98M rows
                        # with zero orphans, against a 60 s command_timeout — so
                        # inline it added up to 60 s to every such update and
                        # was then cancelled, meaning it never actually cleaned
                        # anything (issues/079). MaintenanceJob owns it now, on
                        # a connection that is not answering a user.
                    except Exception as ee:
                        logger.warning("edge sync after SPARQL UPDATE failed (the update is committed; the edge table may lag until the maintenance sweep): %s", ee)

            # Invalidate entity graph cache entries affected by this update
            try:
                from ...cache.entity_graph_cache import _entity_graph_cache
                targets = _entity_graph_cache.collect_invalidation_targets(
                    cr.update_ops, space_id,
                )
                if targets:
                    from vitalgraph.cache.count_cache import _count_cache
                    sm = self._signal_manager or (
                        self.db_impl.get_signal_manager() if self.db_impl else None)
                    _invalidated_graphs = set()
                    for graph_id, entity_uri in targets:
                        _entity_graph_cache.invalidate(space_id, graph_id, entity_uri)
                        if graph_id not in _invalidated_graphs:
                            _count_cache.invalidate_graph(space_id, graph_id)
                            _invalidated_graphs.add(graph_id)
                        if sm:
                            await sm.notify_entity_graph_changed(
                                space_id, graph_id, entity_uri)
                    logger.debug(
                        "Entity+count cache: invalidated %d entries after SPARQL UPDATE",
                        len(targets))
            except Exception as ce:
                logger.warning("Entity graph cache invalidation after SPARQL UPDATE failed (the update is committed; cached entity reads may be stale): %s", ce)

            # Detect KGDocument content changes → enqueue re-segmentation
            try:
                from ...document.segmentation_hooks import (
                    collect_segmentation_targets_from_update_ops,
                    schedule_resegmentation,
                )
                seg_targets = collect_segmentation_targets_from_update_ops(
                    cr.update_ops, space_id,
                )
                if seg_targets:
                    schedule_resegmentation(
                        db_impl=self.db_impl or self._db,
                        space_id=space_id,
                        targets=seg_targets,
                    )
                    logger.debug(
                        "Segmentation hook: detected %d document(s) after SPARQL UPDATE",
                        len(seg_targets))
            except Exception as se:
                logger.warning("Segmentation hook after SPARQL UPDATE failed (the update is committed; changed documents were not queued for re-segmentation): %s", se)

            return True, None

        except Exception as e:
            logger.error("execute_sparql_update(%s) failed: %s", space_id, e,
                         exc_info=True)
            # A bare TimeoutError has no text; name the type so the caller
            # never gets an empty reason (`issues/376` item 9).
            return False, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__

    # ==================================================================
    # Utility
    # ==================================================================

    def get_manager_info(self) -> Dict[str, Any]:
        return {
            'backend_type': 'sparql_sql',
            'connected': self.connected,
            'pool_size': (self.db_impl.connection_pool.get_size()
                          if self.db_impl and self.db_impl.connection_pool else 0),
        }

    def get_signal_manager(self):
        return self._signal_manager or (
            self.db_impl.get_signal_manager() if self.db_impl else None)

    def set_signal_manager(self, signal_manager):
        self._signal_manager = signal_manager

    # ==================================================================
    # Bulk load optimization
    # ==================================================================

    async def drop_indexes_for_bulk_load(self, space_id: str) -> bool:
        """Drop secondary indexes ahead of a bulk load.

        CALLER CONTRACT: this leaves the space UNINDEXED and committed. Pairing
        it with `recreate_indexes_after_bulk_load` is the caller's
        responsibility, and a failure there is not automatically recoverable —
        see the note on that method.
        """
        try:
            async with self._db._pool.acquire() as conn:
                for stmt in self.schema.drop_space_indexes_sql(space_id):
                    # timeout=None: index DDL is not a query and the pool's 60s
                    # command_timeout is a QUERY fence. See recreate() below.
                    await conn.execute(stmt, timeout=None)
            return True
        except Exception as e:
            logger.error("drop_indexes_for_bulk_load(%s) failed: %s", space_id, e)
            return False

    async def recreate_indexes_after_bulk_load(self, space_id: str,
                                                concurrent: bool = True) -> bool:
        """Rebuild the secondary indexes `drop_indexes_for_bulk_load` removed.

        NO STATEMENT TIMEOUT, deliberately. The pool sets `command_timeout=60`,
        which is a fence for QUERIES; an index build is not a query and its cost
        is proportional to the table. Measured on 50,570,000 rows: 21,879 ms
        plain and 40,983 ms CONCURRENTLY — already 68% of that fence, and
        `concurrent=True` is the default, so the default path was the one about
        to cross it (`issues/079`). Under the fence the build is CANCELLED, and
        because the drops are already committed the space is left unindexed.

        A cancelled `CREATE INDEX CONCURRENTLY` also leaves an INVALID index
        behind that PostgreSQL will not use, so the failure is not even
        self-clearing.

        NOT wrapped in a transaction: `CREATE INDEX CONCURRENTLY` cannot run
        inside one. That is why the contract on `drop_indexes_for_bulk_load`
        matters — this pair is not atomic and cannot be made so while
        `concurrent` is true. `bulk_load_with_index_rebuild` is the atomic
        alternative for the non-concurrent case.
        """
        failed = []
        try:
            async with self._db._pool.acquire() as conn:
                for stmt in self.schema.create_space_indexes_sql(space_id):
                    if concurrent:
                        stmt = stmt.replace(
                            'CREATE INDEX', 'CREATE INDEX CONCURRENTLY'
                        )
                    try:
                        await conn.execute(stmt, timeout=None)
                    except Exception as one:
                        # Keep going: one index failing should not cost the rest,
                        # and the caller needs to know WHICH are missing rather
                        # than just that something went wrong.
                        failed.append((stmt, one))
            if failed:
                logger.error(
                    "recreate_indexes(%s): %d of the index builds FAILED — the "
                    "space is missing indexes and queries against it will be "
                    "slow until they are rebuilt. First failure: %s",
                    space_id, len(failed), failed[0][1])
                return False
            return True
        except Exception as e:
            logger.error("recreate_indexes(%s) failed: %s", space_id, e)
            return False

    # ==================================================================
    # Internal helpers
    # ==================================================================

    async def _ensure_term(self, conn, tables: Dict[str, str],
                           term: Identifier,
                           force_type: Optional[str] = None) -> uuid.UUID:
        """Ensure a term exists in the term table, return its UUID.

        ONE term. Callers writing several should use `_ensure_terms`, which
        takes the same locks in a defined order — see `issues/152`.
        """
        args = await self._term_row(conn, tables, term, force_type)
        await conn.execute(
            f"INSERT INTO {tables['term']} "
            f"(term_uuid, term_text, term_type, lang, datatype_id) "
            f"VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING", *args)
        return args[0]

    async def precommit_terms(self, space_id: str, quads: list) -> int:
        """Insert the terms of `quads` in a short transaction of their own.

        `issues/358`. A term row inserted by an open transaction blocks every
        other transaction inserting the same term text until the first commits
        (`INSERT ... ON CONFLICT DO NOTHING` waits on an uncommitted conflicting
        row). Two writes into one space that share any NEW term — a type name,
        a common value — therefore serialize for the whole length of the
        first write's transaction; four concurrent 200-object `/objects` writes
        queued past `lock_timeout` and failed with HTTP 500.

        Committing the terms first, in a transaction that does nothing else,
        leaves the write's own `_ensure_terms` finding them already committed,
        which takes no lock and waits for nothing. Concurrent pre-commits still
        meet on a shared new term, but for the length of one ordered insert, not
        of a whole write.

        Safe to do outside the write: a term row is content-addressed
        (`term_uuid` derives from its text, type, language and datatype), so
        inserting it twice is a no-op, and a write that fails afterwards leaves
        only rows nothing references yet — which is also what a rolled-back
        write's terms used to look like to every other reader. The write still
        ensures its terms itself, so nothing depends on this having run.
        """
        terms = [x for quad in quads for x in quad[:4]]
        if not terms:
            return 0
        t = self.schema.get_table_names(space_id)
        async with self._db._pool.acquire() as conn:
            async with conn.transaction():
                ids = await self._ensure_terms(conn, t, terms)
        return len(set(ids.values()))

    async def _ensure_terms(self, conn, tables: Dict[str, str],
                            terms) -> Dict[Identifier, uuid.UUID]:
        """Ensure many terms exist, inserting them in `term_uuid` ORDER.

        `issues/152`, which is `issues/115` in a path that fix never reached.
        Resolving terms one at a time inside a per-quad loop takes locks on the
        term primary key in the caller's quad order, so two concurrent writers
        whose batches share terms in different orders take the same locks in
        opposite order — a cycle, and one transaction is aborted with 40P01
        with its whole batch discarded. Nothing retries, and in the
        segmentation worker (`_MAX_CONCURRENT = 4`, jobs claimed FOR UPDATE
        SKIP LOCKED) a transient abort is recorded as a permanent job failure.

        Shared terms are the normal case, not an unlucky one: predicates and
        graph URIs repeat across nearly every batch.

        Sorting gives every writer ONE global lock order, so there is no cycle
        to find. It is the same fix, and the same reasoning, as the bulk path's
        `sorted(seen_terms)` in `add_rdf_quads_batch_bulk`.

        Returns a map from the ORIGINAL term to its uuid. Keying on the rdflib
        term is safe because its class and value determine the row: `URIRef`
        and `Literal` of the same text are unequal, and a Literal compares its
        datatype and language too, so two keys that collide here would have
        produced the same term_uuid anyway.
        """
        rows: Dict[uuid.UUID, tuple] = {}
        out: Dict[Identifier, uuid.UUID] = {}
        # One lookup per DISTINCT datatype, not one round trip per typed
        # literal: a 200-object write paid hundreds of identical
        # `SELECT datatype_id ...` round trips here, inside the write's
        # transaction (`issues/358`). Ids do not change within one call.
        dt_cache: Dict[str, Optional[int]] = {}
        for term in terms:
            if term in out:
                continue
            args = await self._term_row(conn, tables, term, dt_cache=dt_cache)
            out[term] = args[0]
            rows.setdefault(args[0], args)
        if rows:
            # Insert only what is not already there. Most of a batch's terms
            # usually exist — predicates and graph URIs always, and every one
            # of them once `precommit_terms` has run (`issues/358`) — and an
            # `ON CONFLICT DO NOTHING` execution per existing row cost ~0.6 ms
            # each: ~350 ms for a 200-object write whose terms all existed.
            # One read finds them. A term another transaction commits after
            # this read is still handled by ON CONFLICT below.
            keys = sorted(rows)
            present = {r[0] for r in await conn.fetch(
                f"SELECT term_uuid FROM {tables['term']} "
                f"WHERE term_uuid = ANY($1::uuid[])", keys)}
            missing = [rows[k] for k in keys if k not in present]
            if missing:
                # One statement, deduplicated, in term_uuid order (`issues/152`).
                await conn.executemany(
                    f"INSERT INTO {tables['term']} "
                    f"(term_uuid, term_text, term_type, lang, datatype_id) "
                    f"VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
                    missing)
        return out

    async def _term_row(self, conn, tables: Dict[str, str],
                        term: Identifier,
                        force_type: Optional[str] = None,
                        dt_cache: Optional[Dict[str, Optional[int]]] = None) -> tuple:
        """Build the term table row for `term`, without writing it.

        Split out of `_ensure_term` so the insert can be ordered across a whole
        batch (`issues/152`). Resolving the datatype may itself insert, which is
        why this still needs a connection.
        """
        term_text = str(term)
        if force_type:
            term_type = force_type
        elif isinstance(term, URIRef):
            term_type = 'U'
        elif isinstance(term, BNode):
            term_type = 'B'
        elif isinstance(term, Literal):
            term_type = 'L'
        else:
            term_type = 'U'
        if term_type == 'U':
            check_uri(term_text)   # issues/283

        # One convention for what gets STORED: term_text is the bare value, so
        # a blank node is `b1` and never `_:b1`. Normalising the uuid input
        # alone would leave the two spellings sharing an id while the stored
        # text still varied by entry point (issues/065).
        from .term_normalize import normalize_term_text
        term_text = normalize_term_text(term_text, term_type)

        lang = None
        datatype_id = None
        if isinstance(term, Literal):
            lang = term.language
            if term.datatype:
                dt_uri = str(term.datatype)
                if dt_cache is not None and dt_uri in dt_cache:
                    datatype_id = dt_cache[dt_uri]
                else:
                    datatype_id = await self._resolve_datatype_id(
                        conn, tables, dt_uri
                    )
                    if dt_cache is not None:
                        dt_cache[dt_uri] = datatype_id

        term_uuid = _generate_term_uuid(term_text, term_type, lang, datatype_id)
        return (term_uuid, term_text, term_type, lang, datatype_id)

    async def _resolve_datatype_id(self, conn, tables: Dict[str, str],
                                    datatype_uri: str) -> Optional[int]:
        """Resolve a datatype URI to its integer ID."""
        row = await conn.fetchrow(
            f"SELECT datatype_id FROM {tables['datatype']} "
            f"WHERE datatype_uri = $1", datatype_uri,
        )
        if row:
            return row['datatype_id']
        # Insert new datatype — invalidate cache so gen picks up the new mapping
        space_id = space_id_for_prefix(tables['datatype'].rsplit("_datatype", 1)[0])
        invalidate_datatype_cache(space_id)
        result = await conn.fetchval(
            f"INSERT INTO {tables['datatype']} (datatype_uri) "
            f"VALUES ($1) ON CONFLICT (datatype_uri) "
            f"DO UPDATE SET datatype_uri = EXCLUDED.datatype_uri "
            f"RETURNING datatype_id",
            datatype_uri,
        )
        # Notify other instances to invalidate their datatype cache
        try:
            sm = self._signal_manager or (self.db_impl.get_signal_manager() if self.db_impl else None)
            if sm:
                await sm.notify_cache_invalidate("datatype", space_id)
        except Exception as e:
            logger.debug("Datatype cache invalidation notify failed (non-critical): %s", e)
        return result

    @staticmethod
    def _term_type_of(term) -> str:
        """The term type for a value in ANY quad position.

        `term_uuid` is a UUIDv5 over `(text, type, ...)`, so a position that
        guesses the type addresses a different term than the one stored. The
        subject, predicate and graph positions used to be hardcoded `'U'` while
        the object beside them was typed from its class — so a blank-node
        subject or graph went in as `'B'` and was looked up as `'U'`, and the
        delete matched no row and reported success (`issues/135`,
        `named_graph_semantics` §4.5).

        An rdflib term carries its own answer, which is why this takes one. A
        caller holding a bare string does not have the answer to give: `"b1"`
        is a blank node label or a literal and nothing in the characters says
        which. Such callers should parse with `nquads_term_to_rdflib`, where
        the `<>`, `_:` and `""` markers make it unambiguous — the same way
        every other layer in this system recognises a term.
        """
        if isinstance(term, URIRef):
            return 'U'
        if isinstance(term, BNode):
            return 'B'
        if isinstance(term, Literal):
            return 'L'
        # Not an rdflib term, so there is no answer to give. Guessing was the
        # defect: `else 'U'` stored arbitrary text as an IDENTIFIER, and a
        # markdown document body really was being written as a URI by
        # `update_type_documentation`.
        #
        # `'L'` would be a better guess and is still a guess. `"b1"` is a blank
        # node label or a literal and the characters cannot say which, so this
        # refuses and lets the caller say. Parse with `nquads_term_to_rdflib`,
        # where `<>`, `_:` and `""` make it explicit -- the way every other
        # layer here recognises a term.
        #
        # Made to raise, reverted, and made to raise again on 2026-08-25. The
        # first sweep instrumented this branch and ran conformance, unit and
        # integration: nine bare strings, all from tests. It was WRONG, because
        # `tests/api` drives a container and that container was two days stale,
        # so the API layer never reached the instrumentation. Re-swept against
        # a rebuilt image: 616 bare strings from six production call sites.
        # Each now passes terms, and the sweep reads zero.
        raise TypeError(
            f"cannot type {term!r} ({type(term).__name__}): a quad position "
            f"needs an rdflib term, because a bare string cannot say whether "
            f"it is a URI, a literal or a blank node label. Parse it first "
            f"with vitalgraph.utils.quad_format_utils.nquads_term_to_rdflib.")

    @staticmethod
    def _infer_rdflib_type(term) -> str:
        """Infer term type from an rdflib Identifier."""
        if isinstance(term, URIRef):
            return 'U'
        if isinstance(term, BNode):
            return 'B'
        if isinstance(term, Literal):
            return 'L'
        return 'U'
