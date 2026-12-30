"""
Analytics Job — periodic computation of KG analytics per space.

Runs once per day (default). Each cycle:
1. Lists all spaces
2. For each space, computes entity/frame/relation/property analytics via SQL
3. Stores results as JSONB in space_analytics table

Can also be triggered on-demand for a single space via trigger_compute().
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional
from vitalgraph.db.sparql_sql.space_names import space_prefix

logger = logging.getLogger(__name__)

# Above this, frame analytics is skipped entirely. Matches the limit
# `_compute_property_analytics` already applies to its GROUP BY queries —
# same job, same cost class, and there was no reason for only one of them
# to be guarded.
_FRAME_ANALYTICS_MAX_QUADS = 5_000_000

# Per-statement budget for the analytics queries (`issues/275`). Set as a
# SESSION value on the job's connection and reset afterwards; see
# `_compute_and_store` for why not `SET LOCAL`.
ANALYTICS_STATEMENT_TIMEOUT = os.getenv("VG_ANALYTICS_STATEMENT_TIMEOUT", "120s")

# Well-known predicates
_VITALTYPE = 'http://vital.ai/ontology/vital-core#vitaltype'
_HAS_EDGE_SOURCE = 'http://vital.ai/ontology/vital-core#hasEdgeSource'
_HAS_EDGE_DESTINATION = 'http://vital.ai/ontology/vital-core#hasEdgeDestination'
_HAS_NAME = 'http://vital.ai/ontology/vital-core#hasName'

# Edge type URIs for relation classification
_EDGE_HAS_KG_RELATION = 'http://vital.ai/ontology/haley-ai-kg#Edge_hasKGRelation'
_EDGE_HAS_ENTITY_KG_FRAME = 'http://vital.ai/ontology/haley-ai-kg#Edge_hasEntityKGFrame'
_EDGE_HAS_KG_SLOT = 'http://vital.ai/ontology/haley-ai-kg#Edge_hasKGSlot'


def _short_name(uri: str) -> str:
    """Extract short display name from a URI."""
    if '#' in uri:
        return uri.rsplit('#', 1)[1]
    if '/' in uri:
        return uri.rsplit('/', 1)[1]
    return uri



def _type_counts_sql(t_quad: str, t_term: str, type_filter: str, gf: str) -> str:
    """Subjects per vitaltype, for the types whose URI passes `type_filter`.

    `type_filter` is a condition on `o_term.term_text`; `$1` is the vitaltype
    predicate URI; `gf` restricts `q` to one graph (or is empty).

    WALKS THE TYPES, then filters their URIs (`issues/383`). The old form joined
    the quads to every term whose text matched (`LIKE '%Slot%'`), which the
    planner served from the trigram index over every term, instance URIs
    included. That index now covers literals only, and a type is a URI. A
    space has a few dozen distinct types, so they are listed with one
    `quad_po` descent each (a loose index scan on (predicate, object)), the
    pattern is applied to that short list, and only the matching types are
    counted. Same rows: a type used only outside the graph joins no quads and
    drops out of the GROUP BY, as before.
    """
    return f"""
        WITH RECURSIVE vt AS (SELECT term_uuid FROM {t_term} WHERE term_text = $1),
        types(o) AS (
            (SELECT q.object_uuid FROM {t_quad} q
              WHERE q.predicate_uuid = (SELECT term_uuid FROM vt)
              ORDER BY q.object_uuid LIMIT 1)
            UNION ALL
            SELECT (SELECT q.object_uuid FROM {t_quad} q
                     WHERE q.predicate_uuid = (SELECT term_uuid FROM vt)
                       AND q.object_uuid > types.o
                     ORDER BY q.object_uuid LIMIT 1)
            FROM types WHERE types.o IS NOT NULL)
        SELECT o_term.term_text AS type_uri, COUNT(DISTINCT q.subject_uuid) AS cnt
        FROM types
        JOIN {t_term} o_term ON o_term.term_uuid = types.o
        JOIN {t_quad} q ON q.predicate_uuid = (SELECT term_uuid FROM vt)
                       AND q.object_uuid = types.o
        WHERE {type_filter}{gf}
        GROUP BY o_term.term_text
        ORDER BY cnt DESC
        LIMIT 50"""

class AnalyticsJob:
    """Computes KG analytics for all spaces periodically.

    Usage::

        job = AnalyticsJob(pool, schema)
        await job.run()          # compute for all spaces
        await job.trigger_compute(space_id)  # compute for one space
    """

    def __init__(self, pool, schema=None):
        """
        Args:
            pool: asyncpg connection pool.
            schema: Optional SparqlSQLSchema instance for table name resolution.
        """
        self._pool = pool
        self._schema = schema

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    async def run(self) -> Dict[str, Any]:
        """Compute analytics for all spaces. Called by ProcessScheduler."""
        results: Dict[str, Any] = {}
        try:
            spaces = await self._list_spaces()
            # HONOUR THE EXCLUSION LIST, as the three other jobs that walk every
            # space do — `maintenance_job.py:545`, `resync_all.py:238` and
            # `backfill_server_properties_task.py:153`, which falls back to the
            # maintenance list deliberately. This one did not, so a space
            # declared off-limits for maintenance was still walked here, and on
            # dev that meant multi-GB benchmark fixtures nobody queries
            # (`issues/213`).
            #
            # An explicit ANALYTICS_EXCLUDE_SPACES wins, including an explicit
            # EMPTY value meaning "compute everything" — the same contract the
            # backfill task states for its own variable, so one setting can
            # cover all four jobs or any one of them can opt out.
            _raw = os.environ.get('ANALYTICS_EXCLUDE_SPACES')
            if _raw is None:
                _raw = os.environ.get('VG_MAINTENANCE_EXCLUDE_SPACES', '')
            _excluded = {x.strip() for x in _raw.split(',') if x.strip()}
            _skipped = sorted(_excluded & set(spaces))
            if _skipped:
                spaces = [sp for sp in spaces if sp not in _excluded]
                logger.info("AnalyticsJob: skipping excluded space(s): %s",
                            ", ".join(_skipped))
            logger.info("AnalyticsJob: computing analytics for %d space(s)", len(spaces))
            for space_id in spaces:
                try:
                    result = await self._compute_and_store(space_id)
                    results[space_id] = result
                except Exception as e:
                    logger.error("AnalyticsJob: failed for space %s: %s", space_id, e, exc_info=True)
                    results[space_id] = {"error": str(e)}
        except Exception as e:
            logger.error("AnalyticsJob: cycle error: %s", e, exc_info=True)
        return results

    async def trigger_analytics(self, space_id: str) -> Optional[Dict[str, Any]]:
        """Compute analytics for ONE space.

        Named for the PROCESS TYPE, which is what `ProcessScheduler.trigger_now`
        dispatches on: it looks up `trigger_<process_type>` and falls through to
        `run()` when there is none. `trigger_compute` did the right work under a
        name the dispatch never looks for, so `process_type="analytics"` with a
        `space_id` ran every space and discarded the parameter — no error, and
        `triggered: true` either way. Measured on a stack with 17 spaces:
        **227 s**, against 0.9 s once scoped.

        Same defect `maintenance` had, and the reason the dispatch is the thing
        to fix rather than each job in turn — see issues/109.
        """
        return await self.trigger_compute(space_id)

    async def trigger_compute(self, space_id: str, graph_uri: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """On-demand computation for a single space, optionally scoped to one graph."""
        return await self._compute_and_store(space_id, graph_uri=graph_uri)

    # ------------------------------------------------------------------
    # Core computation
    # ------------------------------------------------------------------

    async def _compute_and_store(self, space_id: str, graph_uri: Optional[str] = None) -> Dict[str, Any]:
        """Compute all analytics for a space and store in space_analytics table.
        
        If graph_uri is provided, computes analytics scoped to quads in that graph only.
        Results are NOT stored (on-demand graph-filtered view).
        """
        start = time.monotonic()

        async with self._pool.acquire() as conn:
            # 120 s per statement, AS A SESSION SETTING (`issues/275`). This was
            # `SET LOCAL`, which holds only inside a transaction block; on this
            # autocommit connection PostgreSQL warned and kept the instance
            # default (60 s on production), so every analytics query had half
            # its budget and the main KG space's cold-cache run failed at ~59 s
            # after a restart. Not one long transaction instead: the job runs
            # for tens of seconds, and a snapshot held that long stops VACUUM on
            # the tables it reads. Reset before the connection goes back.
            await conn.execute(
                f"SET statement_timeout = '{ANALYTICS_STATEMENT_TIMEOUT}'")
            try:
                # Verify space tables exist
                table_exists = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_name = $1)",
                    f"{space_prefix(space_id)}_rdf_quad"
                )
                if not table_exists:
                    logger.warning("AnalyticsJob: space tables not found for %s, skipping", space_id)
                    return {"space_id": space_id, "skipped": True}

                # Resolve the graph to the CONTEXT UUID the quads are keyed by.
                #
                # This used to resolve `graph.graph_id` and filter with
                # `AND q.graph_id = N`. The quad table has no `graph_id` column --
                # it has `context_uuid` -- so that clause was invalid SQL and EVERY
                # graph-filtered analytics request failed with `column q.graph_id
                # does not exist`. Unfiltered requests never built the clause, which
                # is why it survived: the only caller exercised in tests passes no
                # graph.
                #
                # `graph` still gates existence, so "Graph not found" keeps its
                # meaning; the term lookup is what the filter actually needs. A
                # registered graph whose URI is not a term in this space has no
                # quads, and is reported the same way rather than silently
                # analysing the whole space.
                graph_ctx = None
                if graph_uri:
                    known = await conn.fetchval(
                        "SELECT graph_id FROM graph WHERE space_id = $1 AND graph_uri = $2",
                        space_id, graph_uri
                    )
                    if known is None:
                        return {"space_id": space_id, "error": f"Graph not found: {graph_uri}"}
                    graph_ctx = await conn.fetchval(
                        f"SELECT term_uuid FROM {space_prefix(space_id)}_term WHERE term_text = $1",
                        graph_uri
                    )
                    if graph_ctx is None:
                        return {"space_id": space_id, "error": f"Graph not found: {graph_uri}"}

                entity_analytics = await self._compute_entity_analytics(conn, space_id, graph_ctx)
                frame_analytics = await self._compute_frame_analytics(conn, space_id, graph_ctx)
                relation_analytics = await self._compute_relation_analytics(conn, space_id, graph_ctx)
                property_analytics = await self._compute_property_analytics(conn, space_id, graph_ctx)
            finally:
                try:
                    await conn.execute("RESET statement_timeout")
                except Exception:
                    pass

        elapsed_ms = int((time.monotonic() - start) * 1000)

        analytics_data = {
            "space_id": space_id,
            "entity_analytics": entity_analytics,
            "frame_analytics": frame_analytics,
            "relation_analytics": relation_analytics,
            "property_analytics": property_analytics,
        }

        # Only store if full space computation (not graph-filtered)
        if not graph_uri:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """INSERT INTO space_analytics (space_id, computed_at, computation_time_ms, analytics_json)
                       VALUES ($1, NOW(), $2, $3::jsonb)""",
                    space_id, elapsed_ms, json.dumps(analytics_data)
                )

        logger.info("AnalyticsJob: space=%s graph=%s completed in %dms", space_id, graph_uri or 'all', elapsed_ms)
        return {"space_id": space_id, "computation_time_ms": elapsed_ms, "analytics": analytics_data}

    # ------------------------------------------------------------------
    # Entity analytics
    # ------------------------------------------------------------------

    def _graph_filter(self, graph_ctx, alias: str = 'q') -> str:
        """Return a SQL AND clause restricting `alias` to one graph.

        On `context_uuid`, which is the column the quad table actually has.
        """
        if graph_ctx is not None:
            return f" AND {alias}.context_uuid = '{graph_ctx}'::uuid"
        return ""

    async def _compute_entity_analytics(self, conn, space_id: str, graph_ctx=None) -> Dict[str, Any]:
        """Compute entity type distribution and frame relationship stats."""
        t_quad = f"{space_prefix(space_id)}_rdf_quad"
        t_term = f"{space_prefix(space_id)}_term"
        gf = self._graph_filter(graph_ctx)

        # Type distribution. `rdf_stats` ALREADY HOLDS THIS EXACTLY.
        #
        # `vitaltype` is single-valued per object, so COUNT(DISTINCT subject) for
        # a (vitaltype, type) pair IS the `row_count` the stats table stores. The
        # quad form re-derives from every vitaltype quad with two term joins;
        # measured on a 53M-quad space, identical answers:
        #
        #     quad form   6,282 ms      rdf_stats   14 ms      440x
        #
        # That matters beyond this job. These counts were measured contending
        # with user queries — 20 statements over 1s totalling ~110s in one
        # 3-minute window — and a read queueing behind them cannot be
        # sub-second however well it is planned (`issues/161`).
        #
        # GRAPH-SCOPED REQUESTS USE IT TOO, since `issues/163` put a
        # `context_uuid` on the table. This was gated to whole-space requests
        # while the stats answered only for the space; the gate is gone and the
        # graph filter is applied to the stats rows directly. `sum` over graphs
        # is what the unfiltered case wants, and it is exact either way: one
        # stored row per (pair, graph) means no double counting in either shape.
        #
        # ONE PRECONDITION REMAINS, and it is hard: the table keeps only pairs
        # with row_count >= STATS_MIN_ROW_COUNT (2), so a type with exactly ONE
        # entity is absent. Acceptable for a top-50 distribution ordered by
        # count; not acceptable silently, hence this note and the fallback when
        # the table yields nothing.
        #
        # Per graph that threshold bites slightly harder -- a type with one
        # entity in each of three graphs is stored space-wide and absent from
        # all three per-graph views -- which is the same tail, counted where the
        # query actually looks.
        sf = self._graph_filter(graph_ctx, alias='s')
        # `{space}_edge` carries context_uuid too, and unaliased here.
        ef_gf = (f" AND context_uuid = '{graph_ctx}'::uuid"
                 if graph_ctx is not None else "")
        # The quad-form fallback below aliases its quad tables `type_q`/`src_q`,
        # NOT `q`. Reusing `gf` there emitted `AND q.context_uuid = ...` against
        # a query with no `q`, which is an UndefinedTableError rather than a
        # wrong answer — caught by the graph-scope tests, which is what they are
        # for.
        tq_gf = self._graph_filter(graph_ctx, alias='type_q')
        type_rows = []
        try:
            type_rows = await conn.fetch(f"""
                SELECT o.term_text AS type_uri, sum(s.row_count)::bigint AS cnt
                FROM {space_prefix(space_id)}_rdf_stats s
                JOIN {t_term} p ON p.term_uuid = s.predicate_uuid
                JOIN {t_term} o ON o.term_uuid = s.object_uuid
                WHERE p.term_text = $1 AND o.term_text LIKE '%Entity%'{sf}
                GROUP BY o.term_text
                ORDER BY cnt DESC
                LIMIT 50
            """, _VITALTYPE)
        except Exception as exc:
            # A space predating the table, or one never recomputed.
            logger.debug("analytics: rdf_stats type distribution "
                         "unavailable for %s (%s)", space_id, exc)
            type_rows = []

        if not type_rows:
            type_rows = await conn.fetch(_type_counts_sql(
                t_quad, t_term, "o_term.term_text LIKE '%Entity%'", gf), _VITALTYPE)

        type_distribution = [
            {"type_uri": row["type_uri"], "type_name": _short_name(row["type_uri"]), "count": row["cnt"]}
            for row in type_rows
        ]
        total_count = sum(row["cnt"] for row in type_rows)

        # Entities with at least one frame. THE EDGE TABLE ALREADY HOLDS THIS.
        #
        # The quad form re-derived it with a SIX-WAY JOIN — two quad scans and
        # four term joins — to answer "which subjects are the source of an
        # Edge_hasEntityKGFrame edge", which is one indexed predicate on
        # `{space}_edge`. Measured on a 74.2M-quad space, IDENTICAL answers:
        #
        #     quad form   41,257 ms      edge table   29 ms      1421x
        #
        # Same correction as the type distribution above (6,282 ms -> 14 ms):
        # the derived table exists precisely so these questions are not
        # re-derived from the quads, and this one was still doing it.
        #
        # PRECONDITION, and it is the same one the edge table always carries: a
        # short or unbuilt `{space}_edge` under-counts silently. That is
        # `issues/041`, and it is why the quad form is kept as a fallback rather
        # than deleted — a space whose edge table predates the derivation, or
        # whose backfill has not converged, gets a slow correct answer instead of
        # a fast wrong one.
        with_frames_count = 0
        try:
            _ef = await conn.fetchval(
                f"SELECT term_uuid FROM {t_term} WHERE term_text = $1 "
                f" AND term_type = 'U' LIMIT 1", _EDGE_HAS_ENTITY_KG_FRAME)
            if _ef is not None:
                with_frames_count = await conn.fetchval(
                    f"SELECT COUNT(DISTINCT source_node_uuid) "
                    f"  FROM {space_prefix(space_id)}_edge WHERE edge_type_uuid = $1{ef_gf}",
                    _ef) or 0
        except Exception as exc:
            logger.debug("analytics: edge-table frame count unavailable for "
                         "%s (%s)", space_id, exc)
            with_frames_count = 0

        if not with_frames_count:
            with_frames_count = await conn.fetchval(f"""
                SELECT COUNT(DISTINCT src_term.term_text)
                FROM {t_quad} type_q
                JOIN {t_term} type_p ON type_q.predicate_uuid = type_p.term_uuid
                JOIN {t_term} type_o ON type_q.object_uuid = type_o.term_uuid
                JOIN {t_quad} src_q ON type_q.subject_uuid = src_q.subject_uuid
                JOIN {t_term} src_p ON src_q.predicate_uuid = src_p.term_uuid
                JOIN {t_term} src_term ON src_q.object_uuid = src_term.term_uuid
                WHERE type_p.term_text = $1
                  AND type_o.term_text = $2
                  AND src_p.term_text = $3{tq_gf}
            """, _VITALTYPE, _EDGE_HAS_ENTITY_KG_FRAME, _HAS_EDGE_SOURCE) or 0

        orphan_count = max(0, total_count - with_frames_count)

        # Average frames per entity
        avg_frames = 0.0
        if with_frames_count > 0:
            # Same table, same reason — this is the row COUNT where the one
            # above is the DISTINCT SOURCE count, and both are one scan of the
            # edges of a single type.
            total_frame_edges = 0
            try:
                _ef2 = await conn.fetchval(
                    f"SELECT term_uuid FROM {t_term} WHERE term_text = $1 "
                    f" AND term_type = 'U' LIMIT 1", _EDGE_HAS_ENTITY_KG_FRAME)
                if _ef2 is not None:
                    total_frame_edges = await conn.fetchval(
                        f"SELECT COUNT(*) FROM {space_prefix(space_id)}_edge "
                        f" WHERE edge_type_uuid = $1{ef_gf}", _ef2) or 0
            except Exception:
                total_frame_edges = 0
            if not total_frame_edges:
                total_frame_edges = await conn.fetchval(f"""
                    SELECT COUNT(*)
                    FROM {t_quad} q
                    JOIN {t_term} p_term ON q.predicate_uuid = p_term.term_uuid
                    JOIN {t_term} o_term ON q.object_uuid = o_term.term_uuid
                    WHERE p_term.term_text = $1
                      AND o_term.term_text = $2{gf}
                """, _VITALTYPE, _EDGE_HAS_ENTITY_KG_FRAME) or 0
            avg_frames = round(total_frame_edges / max(with_frames_count, 1), 2)

        return {
            "total_count": total_count,
            "type_distribution": type_distribution,
            "with_frames_count": with_frames_count,
            "orphan_count": orphan_count,
            "avg_frames_per_entity": avg_frames,
        }

    # ------------------------------------------------------------------
    # Frame analytics
    # ------------------------------------------------------------------

    async def _compute_frame_analytics(self, conn, space_id: str, graph_ctx=None) -> Dict[str, Any]:
        """Compute frame and slot type distributions."""
        t_quad = f"{space_prefix(space_id)}_rdf_quad"
        t_term = f"{space_prefix(space_id)}_term"
        gf = self._graph_filter(graph_ctx)

        # SIZE GUARD, checked before anything expensive runs.
        #
        # Every query in here is `COUNT(DISTINCT subject_uuid) GROUP BY object`
        # over the vitaltype predicate, which on a 50M-quad space is ~10M rows
        # on its own. Measured on sp_lead_synth_100k:
        #
        #     frame type distribution      4,801 ms
        #     slot type distribution      15,280 ms
        #     frames without slots        timed out entirely
        #
        # There is nothing cheap to keep — `total_count` is derived from the
        # frame distribution — so the whole section is skipped rather than
        # part-computed, which is what `_compute_property_analytics` does at the
        # same threshold.
        quad_estimate = await conn.fetchval(
            "SELECT reltuples::bigint FROM pg_class WHERE relname = $1",
            t_quad,
        ) or 0

        if quad_estimate > _FRAME_ANALYTICS_MAX_QUADS:
            logger.info(
                "AnalyticsJob: %s has ~%d quads — skipping frame analytics",
                space_id, quad_estimate,
            )
            # None, NOT 0, for every derived number. A zero here reads as "this
            # space has no frames" for a space with 1.1M of them — a wrong value
            # that looks like a real one. `skipped` lets a caller tell "not
            # computed" from "none found"; the empty lists cannot say that
            # themselves, which is a flaw this shares with the property path.
            return {
                "total_count": None,
                "type_distribution": [],
                "total_slot_count": None,
                "slot_type_distribution": [],
                "avg_slots_per_frame": None,
                "without_slots_count": None,
                "skipped": True,
                "skipped_reason": f"space has ~{quad_estimate:,} quads",
            }

        # Frame type distribution
        frame_rows = await conn.fetch(_type_counts_sql(
            t_quad, t_term,
            "o_term.term_text LIKE '%Frame%' AND o_term.term_text NOT LIKE '%Edge%'", gf),
            _VITALTYPE)

        frame_type_distribution = [
            {"type_uri": row["type_uri"], "type_name": _short_name(row["type_uri"]), "count": row["cnt"]}
            for row in frame_rows
        ]
        total_frame_count = sum(row["cnt"] for row in frame_rows)

        # Slot type distribution
        slot_rows = await conn.fetch(_type_counts_sql(
            t_quad, t_term, "o_term.term_text LIKE '%Slot%'", gf), _VITALTYPE)

        slot_type_distribution = [
            {"type_uri": row["type_uri"], "type_name": _short_name(row["type_uri"]), "count": row["cnt"]}
            for row in slot_rows
        ]
        total_slot_count = sum(row["cnt"] for row in slot_rows)

        # Avg slots per frame
        avg_slots_per_frame = round(total_slot_count / max(total_frame_count, 1), 2)

        # Frames without slots (frames not appearing as source in Edge_hasKGSlot)
        #
        # The most expensive query here by far: a six-table join, the quad table
        # twice plus four term joins, with no graph filter. Reachable only under
        # the size guard at the top of this function.
        frames_with_slots = await conn.fetchval(f"""
            SELECT COUNT(DISTINCT src_term.term_text)
            FROM {t_quad} type_q
            JOIN {t_term} type_p ON type_q.predicate_uuid = type_p.term_uuid
            JOIN {t_term} type_o ON type_q.object_uuid = type_o.term_uuid
            JOIN {t_quad} src_q ON type_q.subject_uuid = src_q.subject_uuid
            JOIN {t_term} src_p ON src_q.predicate_uuid = src_p.term_uuid
            JOIN {t_term} src_term ON src_q.object_uuid = src_term.term_uuid
            WHERE type_p.term_text = $1
              AND type_o.term_text = $2
              AND src_p.term_text = $3
        """, _VITALTYPE, _EDGE_HAS_KG_SLOT, _HAS_EDGE_SOURCE) or 0

        without_slots_count = max(0, total_frame_count - frames_with_slots)

        return {
            "total_count": total_frame_count,
            "type_distribution": frame_type_distribution,
            "total_slot_count": total_slot_count,
            "slot_type_distribution": slot_type_distribution,
            "avg_slots_per_frame": avg_slots_per_frame,
            "without_slots_count": without_slots_count,
            "skipped": False,
        }

    # ------------------------------------------------------------------
    # Relation analytics
    # ------------------------------------------------------------------

    async def _compute_relation_analytics(self, conn, space_id: str, graph_ctx=None) -> Dict[str, Any]:
        """Compute edge type distribution and classification."""
        t_quad = f"{space_prefix(space_id)}_rdf_quad"
        t_term = f"{space_prefix(space_id)}_term"
        gf = self._graph_filter(graph_ctx)
        # `rdf_stats` is aliased `s` in the edge-type query below; the graph
        # filter has to name that alias rather than the quad table's default.
        sf = self._graph_filter(graph_ctx, alias='s')

        # Edge type distribution — from `rdf_stats`, the same correction as the
        # ENTITY type distribution above and for the same reason: `vitaltype` is
        # single-valued, so COUNT(DISTINCT subject) for a (vitaltype, type) pair
        # IS the stored row_count. Measured on a 74.2M-quad space, identical
        # answers across all three edge types:
        #
        #     quad form   9,830 ms      rdf_stats   4 ms
        #
        # Same precondition, same fallback: the table keeps only pairs with
        # row_count >= STATS_MIN_ROW_COUNT, so a type with exactly one edge is
        # absent, and an empty result falls through to the quad form below.
        edge_rows = []
        try:
            edge_rows = await conn.fetch(f"""
                SELECT o.term_text AS type_uri, sum(s.row_count)::bigint AS cnt
                FROM {space_prefix(space_id)}_rdf_stats s
                JOIN {t_term} p ON p.term_uuid = s.predicate_uuid
                JOIN {t_term} o ON o.term_uuid = s.object_uuid
                WHERE p.term_text = $1 AND o.term_text LIKE '%Edge\\_%'{sf}
                GROUP BY o.term_text
                ORDER BY cnt DESC
                LIMIT 50
            """, _VITALTYPE)
        except Exception as exc:
            logger.debug("analytics: rdf_stats edge distribution unavailable "
                         "for %s (%s)", space_id, exc)
            edge_rows = []

        if not edge_rows:
            edge_rows = await conn.fetch(_type_counts_sql(
                t_quad, t_term, "o_term.term_text LIKE '%Edge_%'", gf), _VITALTYPE)

        edge_type_distribution = [
            {"type_uri": row["type_uri"], "type_name": _short_name(row["type_uri"]), "count": row["cnt"]}
            for row in edge_rows
        ]
        total_edge_count = sum(row["cnt"] for row in edge_rows)

        # Classify specific edge types
        edge_type_map = {row["type_uri"]: row["cnt"] for row in edge_rows}
        inter_entity_count = edge_type_map.get(_EDGE_HAS_KG_RELATION, 0)
        entity_frame_count = edge_type_map.get(_EDGE_HAS_ENTITY_KG_FRAME, 0)
        frame_slot_count = edge_type_map.get(_EDGE_HAS_KG_SLOT, 0)

        # Most connected entities (top 10 by total edge count from edge table)
        most_connected = []
        try:
            t_edge = f"{space_prefix(space_id)}_edge"
            connected_rows = await conn.fetch(f"""
                SELECT term.term_text AS entity_uri, edge_count
                FROM (
                    SELECT node_uuid, COUNT(*) AS edge_count FROM (
                        SELECT source_node_uuid AS node_uuid FROM {t_edge}
                        UNION ALL
                        SELECT dest_node_uuid AS node_uuid FROM {t_edge}
                    ) all_nodes
                    GROUP BY node_uuid
                    ORDER BY edge_count DESC
                    LIMIT 10
                ) top_nodes
                JOIN {t_term} term ON top_nodes.node_uuid = term.term_uuid
                ORDER BY edge_count DESC
            """)
            for row in connected_rows:
                most_connected.append({
                    "entity_uri": row["entity_uri"],
                    "entity_name": _short_name(row["entity_uri"]),
                    "edge_count": row["edge_count"],
                })
        except Exception as e:
            logger.warning("AnalyticsJob: most_connected query failed for %s: %s", space_id, e)

        return {
            "total_edge_count": total_edge_count,
            "edge_type_distribution": edge_type_distribution,
            "inter_entity_relation_count": inter_entity_count,
            "entity_frame_edge_count": entity_frame_count,
            "frame_slot_edge_count": frame_slot_count,
            "most_connected_entities": most_connected,
        }

    # ------------------------------------------------------------------
    # Property analytics
    # ------------------------------------------------------------------

    async def _compute_property_analytics(self, conn, space_id: str, graph_ctx=None) -> Dict[str, Any]:
        """Compute predicate usage and literal type distributions.

        For large spaces (>5M quads), skips the expensive GROUP BY queries
        and returns only the distinct predicate count (which uses an index scan).
        """
        t_quad = f"{space_prefix(space_id)}_rdf_quad"
        t_term = f"{space_prefix(space_id)}_term"
        gf = self._graph_filter(graph_ctx)

        # Quick row estimate to decide whether full analytics is feasible
        quad_estimate = await conn.fetchval(
            f"SELECT reltuples::bigint FROM pg_class WHERE relname = $1",
            t_quad,
        ) or 0

        # Distinct predicate count. NOT free, whatever this comment used to
        # claim: "fast — index-only scan on predicate_uuid" is true of the plan
        # and false of the cost, because an index-only scan of 50M rows is still
        # a scan of 50M rows. Measured 4.1 s on a 50.5M-quad space, to return 21
        # (`issues/213`).
        #
        # It stays ABOVE the size guard deliberately — see the note beside the
        # skip return, which wants a real number there. What made it expensive
        # was running on benchmark fixtures at all, and the exclusion list in
        # `run()` is what stops that.
        #
        # FROM THE STATS TABLE ON A LARGE UNFILTERED SPACE (`issues/275`). On the
        # 79.5M-quad main KG space the scan read all of `quad_po` (79.5M entries)
        # to return 28: 31.5 s warm, past 60 s cold, which failed the job once
        # per restart. `{space}_rdf_pred_stats` holds one row per predicate,
        # rebuilt by the stats recompute (`STATS_RECOMPUTE_INTERVAL_S`, hourly),
        # so the same number is a count of a few dozen rows — as of the last
        # recompute, which `distinct_predicate_count_source` says. Graph-filtered
        # requests keep the scan (the stats are not per graph), and so do small
        # spaces and a space whose stats table is empty or absent.
        distinct_pred_count, pred_count_source = None, "rdf_quad"
        if not gf and quad_estimate > _FRAME_ANALYTICS_MAX_QUADS:
            try:
                n = await conn.fetchval(
                    f"SELECT count(*) FROM {space_prefix(space_id)}_rdf_pred_stats WHERE row_count > 0")
                if n:
                    distinct_pred_count, pred_count_source = n, "rdf_pred_stats"
            except Exception as exc:
                logger.debug("AnalyticsJob: %s rdf_pred_stats unavailable (%s); "
                             "counting from the quad table", space_id, exc)
        if distinct_pred_count is None:
            distinct_pred_count = await conn.fetchval(f"""
                SELECT COUNT(DISTINCT predicate_uuid) FROM {t_quad} q WHERE 1=1{gf}
            """) or 0

        if quad_estimate > 5_000_000:
            logger.info(
                "AnalyticsJob: %s has ~%d quads — skipping expensive property analytics",
                space_id, quad_estimate,
            )
            # Same shape as _compute_frame_analytics. The empty lists cannot say
            # for themselves whether they mean "none found" or "not computed",
            # and the UI gates its charts on `.length > 0` — so a skip rendered
            # nothing at all, silently, with no indication why. `skipped` is what
            # lets a caller tell the two apart.
            #
            # distinct_predicate_count is REAL even here: computed above the
            # guard, so it is not nulled — the UI has one honest number instead
            # of a blank panel. On these spaces it comes from rdf_pred_stats
            # (`issues/275`), so it no longer costs a scan of the quad table.
            return {
                "distinct_predicate_count": distinct_pred_count,
                "distinct_predicate_count_source": pred_count_source,
                "top_predicates": [],
                "literal_type_distribution": [],
                "skipped": True,
                "skipped_reason": f"space has ~{quad_estimate:,} quads",
                # Retained: older callers may read it. Nothing in this repo does.
                "skipped_detail": f"space too large (~{quad_estimate} quads)",
            }

        # Top 20 predicates by usage
        pred_rows = await conn.fetch(f"""
            SELECT p_term.term_text AS predicate_uri, COUNT(*) AS cnt
            FROM {t_quad} q
            JOIN {t_term} p_term ON q.predicate_uuid = p_term.term_uuid
            WHERE 1=1{gf}
            GROUP BY p_term.term_text
            ORDER BY cnt DESC
            LIMIT 20
        """)
        top_predicates = [
            {"predicate_uri": row["predicate_uri"], "short_name": _short_name(row["predicate_uri"]), "count": row["cnt"]}
            for row in pred_rows
        ]

        # Literal type distribution (datatype of object terms that are literals)
        literal_rows = await conn.fetch(f"""
            SELECT
                COALESCE(dt.datatype_uri, 'xsd:string') AS type_uri,
                COUNT(*) AS cnt
            FROM {t_term} t
            LEFT JOIN {space_prefix(space_id)}_datatype dt ON t.datatype_id = dt.datatype_id
            WHERE t.term_type = 'L'
            GROUP BY dt.datatype_uri
            ORDER BY cnt DESC
        """)
        literal_type_distribution = [
            {"type_uri": row["type_uri"], "type_name": _short_name(row["type_uri"]), "count": row["cnt"]}
            for row in literal_rows
        ]

        return {
            "distinct_predicate_count": distinct_pred_count,
            "distinct_predicate_count_source": pred_count_source,
            "top_predicates": top_predicates,
            "literal_type_distribution": literal_type_distribution,
            "skipped": False,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _list_spaces(self) -> List[str]:
        """Space ids that have backing storage.

        Excludes ORPHANS — rows in `space` whose tables no longer exist, which
        integration runs leave behind when teardown does not complete. Computing
        analytics for one fails every cycle ("space tables not found"), and
        there were 9 of them here. The row itself is left alone: spaces are
        explicitly managed and removing one is an operator's decision, not a
        background job's.

        Two round trips, not one per space: the quad table's name comes from
        `space_prefix`, so it is computed here rather than in SQL.
        """
        async with self._pool.acquire() as conn:
            ids = [r["space_id"] for r in await conn.fetch(
                "SELECT space_id FROM space ORDER BY space_id")]
            quad = {sid: f"{space_prefix(sid)}_rdf_quad" for sid in ids}
            present = {r["tablename"] for r in await conn.fetch(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename = ANY($1::text[])",
                list(quad.values()))}
        return [sid for sid in ids if quad[sid] in present]
