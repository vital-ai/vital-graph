"""
KG Type Search Index Setup.

Provides utilities to register the `kgtype_default` vector index,
FTS index, and associated search mappings for a space.
Called during space initialization to ensure every space has
KG Type search infrastructure out of the box.

Follows the same pattern as document/vector_index_setup.py.
"""

import logging
from typing import Optional
from vitalgraph.db.sparql_sql.space_names import space_prefix

logger = logging.getLogger(__name__)

# Default index configuration
KGTYPE_INDEX_NAME = "kgtype_default"
DEFAULT_DIMENSIONS = 384
DEFAULT_DISTANCE_METRIC = "cosine"
DEFAULT_PROVIDER = "vitalsigns_onnx"
DEFAULT_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_DESCRIPTION = "KG Type embeddings for type search (entity, frame, slot types)"

# Property URIs
PROP_NAME = "http://vital.ai/ontology/vital-core#hasName"
PROP_DESCRIPTION = "http://vital.ai/ontology/haley-ai-kg#hasKGraphDescription"
PROP_SLOT_TYPE_NAME = "http://vital.ai/ontology/haley-ai-kg#hasKGSlotTypeName"
PROP_SLOT_TYPE_LABEL = "http://vital.ai/ontology/haley-ai-kg#hasKGSlotTypeLabel"

# FTS weights (`fts_weights`): a type's name or label ranks A, its descriptions
# B; anything else (e.g. linked documentation) stays D. Full-text type search
# then ranks "Certainty" first for "certain" rather than types whose
# description repeats the word. Hybrid search ignores field weights.
DEFAULT_WEIGHTS = {
    PROP_NAME: "A",
    PROP_SLOT_TYPE_NAME: "A",
    PROP_SLOT_TYPE_LABEL: "A",
    PROP_DESCRIPTION: "B",
}

TYPE_URI_ENTITY = "http://vital.ai/ontology/haley-ai-kg#KGEntityType"
TYPE_URI_FRAME = "http://vital.ai/ontology/haley-ai-kg#KGFrameType"
TYPE_URI_SLOT = "http://vital.ai/ontology/haley-ai-kg#KGSlotType"

# Older versions also created KGEntityType and KGFrameType mappings. Each added
# one property to the base mapping: hasKGEntityTypeDescription /
# hasKGFrameTypeDescription. The ontology declares those on INSTANCES (KGEntity,
# KGFrame), not on the type classes, and VitalSigns refuses them on a type
# object, so they never matched and the mappings indexed exactly what the base
# mapping does. A type's description is hasKGraphDescription
# (constants.TYPE_GRAPH_DESCRIPTION_PROPERTY). `remove_redundant_type_mappings`
# deletes them from existing spaces.
REDUNDANT_TYPE_MAPPINGS = (TYPE_URI_ENTITY, TYPE_URI_FRAME)
DEAD_TYPE_PROPERTIES = (
    "http://vital.ai/ontology/haley-ai-kg#hasKGEntityTypeDescription",
    "http://vital.ai/ontology/haley-ai-kg#hasKGFrameTypeDescription",
)


async def ensure_kgtype_index(
    conn,
    space_id: str,
    *,
    dimensions: int = DEFAULT_DIMENSIONS,
    distance_metric: str = DEFAULT_DISTANCE_METRIC,
    provider: str = DEFAULT_PROVIDER,
    model_name: str = DEFAULT_MODEL,
    description: str = DEFAULT_DESCRIPTION,
) -> bool:
    """
    Ensure the kgtype_default vector index exists for the given space.

    Creates the index entry in {space_id}_vector_index if it doesn't exist,
    and creates the corresponding vec_{index_name} table.

    Returns:
        True if created or already exists, False on error.
    """
    vector_index_table = f"{space_prefix(space_id)}_vector_index"
    vec_table = f"{space_prefix(space_id)}_vec_{KGTYPE_INDEX_NAME}"

    try:
        row = await conn.fetchrow(
            f"SELECT index_name FROM {vector_index_table} WHERE index_name = $1",
            KGTYPE_INDEX_NAME,
        )
        if row:
            logger.debug("kgtype_default index already exists for space %s", space_id)
            return True

        await conn.execute(
            f"""
            INSERT INTO {vector_index_table}
                (index_name, dimensions, distance_metric, provider, model_name, description)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (index_name) DO NOTHING
            """,
            KGTYPE_INDEX_NAME,
            dimensions,
            distance_metric,
            provider,
            model_name,
            description,
        )

        # Create the vector storage table
        await conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {vec_table} (
                subject_uuid    UUID NOT NULL,
                context_uuid    UUID NOT NULL,
                embedding       vector({dimensions}),
                search_text     TEXT,
                updated_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (subject_uuid, context_uuid)
            )
        """)

        # Create HNSW index for vector similarity search
        await conn.execute(f"""
            CREATE INDEX IF NOT EXISTS {vec_table}_hnsw_idx
            ON {vec_table}
            USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64)
        """)

        logger.info(
            "Created kgtype_default vector index for space %s: "
            "dimensions=%d, provider=%s, model=%s",
            space_id, dimensions, provider, model_name,
        )
        return True

    except Exception as e:
        logger.error("Error creating kgtype_default index for %s: %s", space_id, e)
        return False


async def ensure_kgtype_fts_index(conn, space_id: str) -> bool:
    """
    Ensure the kgtype_default FTS index exists for the given space.

    Returns:
        True if created or already exists, False on error.
    """
    try:
        from vitalgraph.vectorization.fts_index_lifecycle import ensure_fts_index
        return await ensure_fts_index(conn, space_id, KGTYPE_INDEX_NAME)
    except Exception as e:
        logger.error("Error creating kgtype_default FTS index for %s: %s", space_id, e)
        return False


async def ensure_kgtype_mappings(conn, space_id: str) -> bool:
    """
    Ensure search mappings exist for KG Type search.

    Creates:
      - Base mapping (every KG type): hasName + hasKGraphDescription
      - KGSlotType override: + hasKGSlotTypeName + hasKGSlotTypeLabel, the
        only type class the ontology gives other text properties

    Entity, frame and relation types use the base mapping.

    Returns:
        True if all mappings created/exist, False on error.
    """
    mapping_table = f"{space_prefix(space_id)}_search_mapping"
    property_table = f"{space_prefix(space_id)}_search_mapping_property"

    mapping_defs = [
        # Base mapping (any type without a specific override)
        {
            "type_uri": None,
            "properties": [PROP_NAME, PROP_DESCRIPTION],
        },
        # KGSlotType
        {
            "type_uri": TYPE_URI_SLOT,
            "properties": [PROP_NAME, PROP_SLOT_TYPE_NAME, PROP_SLOT_TYPE_LABEL, PROP_DESCRIPTION],
        },
    ]

    try:
        for mdef in mapping_defs:
            type_uri = mdef["type_uri"]

            # Check if this mapping already exists
            if type_uri:
                row = await conn.fetchrow(
                    f"""SELECT mapping_id FROM {mapping_table}
                        WHERE mapping_type = 'kgtype' AND index_name = $1 AND type_uri = $2""",
                    KGTYPE_INDEX_NAME, type_uri,
                )
            else:
                row = await conn.fetchrow(
                    f"""SELECT mapping_id FROM {mapping_table}
                        WHERE mapping_type = 'kgtype' AND index_name = $1 AND type_uri IS NULL""",
                    KGTYPE_INDEX_NAME,
                )

            if row:
                continue

            # Create mapping
            mapping_id = await conn.fetchval(
                f"""
                INSERT INTO {mapping_table}
                    (mapping_type, type_uri, index_name, enabled, source_type,
                     separator, include_pred_name)
                VALUES ('kgtype', $1, $2, TRUE, 'properties', '. ', FALSE)
                RETURNING mapping_id
                """,
                type_uri, KGTYPE_INDEX_NAME,
            )

            # Add properties (with their FTS weight where the table has the column)
            for ordinal, prop_uri in enumerate(mdef["properties"], start=1):
                await conn.execute(
                    f"""
                    INSERT INTO {property_table}
                        (mapping_id, property_uri, property_role, ordinal)
                    VALUES ($1, $2, 'include', $3)
                    """,
                    mapping_id, prop_uri, ordinal,
                )
            await _ensure_default_weights(conn, space_id, mapping_id)

            label = type_uri.rsplit("#", 1)[-1] if type_uri else "base"
            logger.info(
                "Created kgtype_default mapping for %s: %s (mapping_id=%d, %d props)",
                space_id, label, mapping_id, len(mdef["properties"]),
            )

        return True

    except Exception as e:
        logger.error("Error creating kgtype_default mappings for %s: %s", space_id, e)
        return False


async def _ensure_default_weights(conn, space_id: str,
                                  mapping_id: Optional[int] = None) -> int:
    """Give kgtype_default mapping properties their `DEFAULT_WEIGHTS`; return
    how many properties changed.

    Only mappings with NO weight on any property are touched, so weights an
    operator set are never overwritten. (To keep a mapping unweighted, set
    one of its properties to D explicitly.) A no-op, returning 0, on a database without the
    `weight` column (`migrate_fts_field_weights` not run).
    """
    from vitalgraph.db.sparql_sql.fts_weights import WEIGHT_COLUMN, has_column
    p = space_prefix(space_id)
    if not await has_column(conn, f"{p}_search_mapping_property", WEIGHT_COLUMN):
        return 0
    res = await conn.execute(
        f"""
        UPDATE {p}_search_mapping_property mp
        SET weight = w.weight
        FROM unnest($2::text[], $3::text[]) AS w(property_uri, weight),
             {p}_search_mapping m
        WHERE mp.mapping_id = m.mapping_id
          AND m.mapping_type = 'kgtype' AND m.index_name = $1
          AND ($4::int IS NULL OR m.mapping_id = $4)
          AND mp.property_uri = w.property_uri
          AND mp.property_role = 'include'
          AND NOT EXISTS (SELECT 1 FROM {p}_search_mapping_property x
                          WHERE x.mapping_id = m.mapping_id AND x.weight IS NOT NULL)
        """,
        KGTYPE_INDEX_NAME, list(DEFAULT_WEIGHTS), list(DEFAULT_WEIGHTS.values()),
        mapping_id)
    return int(res.split()[-1])


async def _mapping_shapes(conn, space_id: str) -> dict:
    """{type_uri or '': what decides the search text} for the space's
    kgtype_default mappings: the mapping settings and its (property, role,
    weight) rows, less `DEAD_TYPE_PROPERTIES` (they never matched)."""
    from vitalgraph.db.sparql_sql.fts_weights import WEIGHT_COLUMN, has_column
    p = space_prefix(space_id)
    weight = ("coalesce(mp.weight, '')"
              if await has_column(conn, f"{p}_search_mapping_property", WEIGHT_COLUMN)
              else "''")
    rows = await conn.fetch(
        f"""
        SELECT coalesce(m.type_uri, '') AS t, m.mapping_id, m.enabled, m.source_type,
               m.separator, m.include_pred_name,
               coalesce(array_agg(mp.property_uri || '|' || mp.property_role || '|' || {weight}
                                  ORDER BY mp.property_uri, mp.property_role)
                        FILTER (WHERE mp.property_id IS NOT NULL
                                AND mp.property_uri <> ALL($2::text[])),
                        '{{}}') AS props
        FROM {p}_search_mapping m
        LEFT JOIN {p}_search_mapping_property mp ON mp.mapping_id = m.mapping_id
        WHERE m.mapping_type = 'kgtype' AND m.index_name = $1
        GROUP BY m.mapping_id
        """,
        KGTYPE_INDEX_NAME, list(DEAD_TYPE_PROPERTIES))
    return {r["t"]: (r["mapping_id"], (r["enabled"], r["source_type"], r["separator"],
                                       r["include_pred_name"], tuple(r["props"])))
            for r in rows}


async def remove_redundant_type_mappings(conn, space_id: str) -> dict:
    """Delete the space's KGEntityType and KGFrameType kgtype_default mappings
    (`REDUNDANT_TYPE_MAPPINGS`), with their property and routing rows.
    Idempotent.

    Returns `{removed, text_changed}`. `text_changed` is True when a removed
    mapping did not index the same text as the base mapping (an operator
    customised it), so the caller must re-index the types. A mapping as older
    versions created it differs from the base only by a dead property, so
    removing it changes nothing.
    """
    plan = await plan_redundant_type_mappings(conn, space_id)
    if plan["mapping_ids"]:
        await conn.execute(
            f"DELETE FROM {space_prefix(space_id)}_search_mapping "
            f"WHERE mapping_id = ANY($1::int[])", plan["mapping_ids"])
    return {"removed": len(plan["mapping_ids"]), "text_changed": plan["text_changed"]}


async def plan_redundant_type_mappings(conn, space_id: str) -> dict:
    """What `remove_redundant_type_mappings` would do, without doing it:
    `{mapping_ids, text_changed}`."""
    shapes = await _mapping_shapes(conn, space_id)
    base = shapes.get("", (None, None))[1]
    gone = [shapes[t] for t in REDUNDANT_TYPE_MAPPINGS if t in shapes]
    return {"mapping_ids": [mid for mid, _ in gone],
            "text_changed": any(shape != base for _, shape in gone)}


async def setup_kgtype_search(conn, space_id: str) -> bool:
    """
    One-shot setup: create vector index, FTS index, and mappings for KG Type search.

    Call this during space initialization or via admin endpoint.

    Args:
        conn: asyncpg connection.
        space_id: Space identifier.

    Returns:
        True if all components are ready.
    """
    index_ok = await ensure_kgtype_index(conn, space_id)
    if not index_ok:
        return False

    fts_ok = await ensure_kgtype_fts_index(conn, space_id)
    if not fts_ok:
        logger.warning("kgtype_default FTS index setup failed for %s (non-critical)", space_id)

    mapping_ok = await ensure_kgtype_mappings(conn, space_id)
    return mapping_ok


# ---------------------------------------------------------------------------
# Provisioning an existing space through the API (kgtypes_as_graph_objects V4)
# ---------------------------------------------------------------------------

# The mappings `ensure_kgtype_mappings` creates: base ('') and KGSlotType.
REQUIRED_MAPPINGS = ("", TYPE_URI_SLOT)
EXPECTED_MAPPINGS = len(REQUIRED_MAPPINGS)
_RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


async def _field_weights_state(conn, space_id: str) -> Optional[bool]:
    """Whether the kgtype mappings have FTS field weights: False when POST
    search-setup would still apply `DEFAULT_WEIGHTS` (a space set up before
    field weighting, 0.0.51 or earlier), True when it would not (the defaults,
    or weights an operator set), None when the database has no `weight` column
    (`migrate_fts_field_weights` not run). Mirrors `_ensure_default_weights`."""
    from vitalgraph.db.sparql_sql.fts_weights import WEIGHT_COLUMN, has_column
    p = space_prefix(space_id)
    if not await has_column(conn, f"{p}_search_mapping_property", WEIGHT_COLUMN):
        return None
    total, unweighted = await conn.fetchrow(
        f"""
        SELECT count(*),
               count(*) FILTER (
                 WHERE EXISTS (SELECT 1 FROM {p}_search_mapping_property mp
                               WHERE mp.mapping_id = m.mapping_id AND mp.property_role = 'include'
                                 AND mp.property_uri = ANY($2::text[]))
                   AND NOT EXISTS (SELECT 1 FROM {p}_search_mapping_property x
                                   WHERE x.mapping_id = m.mapping_id AND x.weight IS NOT NULL))
        FROM {p}_search_mapping m
        WHERE m.mapping_type = 'kgtype' AND m.index_name = $1
        """,
        KGTYPE_INDEX_NAME, list(DEFAULT_WEIGHTS))
    return total > 0 and unweighted == 0        # no mappings: not set up, so not weighted


async def kgtype_search_status(conn, space_id: str) -> dict:
    """Which parts of KG type search the space has. `ready` = all of them."""
    p = space_prefix(space_id)
    vec_row = await conn.fetchval(
        f"SELECT count(*) FROM {p}_vector_index WHERE index_name = $1", KGTYPE_INDEX_NAME)
    fts_row = await conn.fetchval(
        f"SELECT count(*) FROM {p}_fts_index WHERE index_name = $1", KGTYPE_INDEX_NAME)
    vec_table, fts_table = await conn.fetchrow(
        "SELECT to_regclass($1) IS NOT NULL, to_regclass($2) IS NOT NULL",
        f"{p}_vec_{KGTYPE_INDEX_NAME}", f"{p}_fts_{KGTYPE_INDEX_NAME}")
    mappings = await conn.fetchval(
        f"SELECT count(DISTINCT coalesce(type_uri, '')) FROM {p}_search_mapping "
        f"WHERE mapping_type = 'kgtype' AND index_name = $1 "
        f"AND coalesce(type_uri, '') = ANY($2::text[])",
        KGTYPE_INDEX_NAME, list(REQUIRED_MAPPINGS))
    vector_index = bool(vec_row) and vec_table
    fts_index = bool(fts_row) and fts_table
    n_maps, with_doc = await _documentation_state(conn, space_id)
    return {
        "field_weights": await _field_weights_state(conn, space_id),
        "vector_index": vector_index,
        "fts_index": fts_index,
        "mappings": int(mappings),
        "mappings_expected": EXPECTED_MAPPINGS,
        "ready": vector_index and fts_index and mappings >= EXPECTED_MAPPINGS,
        "documentation": n_maps > 0 and with_doc == n_maps,
    }


async def _enqueue_existing_types(conn, space_id: str) -> int:
    """Queue every KG type object already in the space (any graph) for an index
    sync, so the regular index-sync worker embeds and FTS-indexes them. Types
    written before the mappings existed were never indexed."""
    from vitalgraph.vectorization.auto_sync import _generate_term_uuid
    from vitalgraph.vectorization.vector_populator import _resolve_vitaltype_filter
    from vitalgraph.vectorization import index_sync_queue as Q

    classes = _resolve_vitaltype_filter("kgtype") or [TYPE_URI_ENTITY, TYPE_URI_FRAME, TYPE_URI_SLOT]
    rows = await conn.fetch(
        f"SELECT DISTINCT context_uuid, subject_uuid FROM {space_prefix(space_id)}_rdf_quad "
        f"WHERE predicate_uuid = $1 AND object_uuid = ANY($2::uuid[])",
        _generate_term_uuid(_RDF_TYPE), [_generate_term_uuid(c) for c in classes])
    by_graph: dict = {}
    for r in rows:
        by_graph.setdefault(r["context_uuid"], []).append(r["subject_uuid"])
    queued = 0
    for ctx in sorted(by_graph):
        queued += await Q.enqueue(conn, space_id, ctx, by_graph[ctx], "upsert")
    return queued


PROP_DOC_CONTENT = "http://vital.ai/ontology/haley-ai-kg#hasKGDocumentContent"


async def _documentation_state(conn, space_id: str) -> tuple:
    """(kgtype mappings, how many of them include the linked documentation)."""
    p = space_prefix(space_id)
    row = await conn.fetchrow(
        f"SELECT count(*) AS n, count(mp.property_id) AS with_doc FROM {p}_search_mapping m "
        f"LEFT JOIN {p}_search_mapping_property mp ON mp.mapping_id = m.mapping_id "
        f"  AND mp.property_uri = $2 AND mp.property_role = 'include' "
        f"WHERE m.mapping_type = 'kgtype' AND m.index_name = $1",
        KGTYPE_INDEX_NAME, PROP_DOC_CONTENT)
    return int(row["n"]), int(row["with_doc"])


async def _set_documentation(conn, space_id: str, include: bool) -> bool:
    """Add (or remove) hasKGDocumentContent on every kgtype_default mapping, last
    in order. True if anything changed. See `vectorization.kgtype_documentation`."""
    p = space_prefix(space_id)
    if include:
        res = await conn.execute(
            f"INSERT INTO {p}_search_mapping_property (mapping_id, property_uri, property_role, ordinal) "
            f"SELECT m.mapping_id, $2, 'include', "
            f"  coalesce((SELECT max(ordinal) FROM {p}_search_mapping_property x "
            f"            WHERE x.mapping_id = m.mapping_id), 0) + 1 "
            f"FROM {p}_search_mapping m WHERE m.mapping_type = 'kgtype' AND m.index_name = $1 "
            f"ON CONFLICT (mapping_id, property_uri) DO NOTHING",
            KGTYPE_INDEX_NAME, PROP_DOC_CONTENT)
    else:
        res = await conn.execute(
            f"DELETE FROM {p}_search_mapping_property mp USING {p}_search_mapping m "
            f"WHERE mp.mapping_id = m.mapping_id AND m.mapping_type = 'kgtype' "
            f"AND m.index_name = $1 AND mp.property_uri = $2",
            KGTYPE_INDEX_NAME, PROP_DOC_CONTENT)
    return not res.endswith(" 0")


async def provision_kgtype_search(conn, space_id: str,
                                  include_documentation: Optional[bool] = None) -> dict:
    """Give an existing space KG type search, idempotently.

    In one transaction, serialized per space by an advisory lock: create
    whatever of the `kgtype_default` vector index, FTS index and two mappings
    is missing (the `ensure_*` functions skip what exists, so a re-run creates
    nothing and no duplicate mappings), then queue the space's existing KG type
    objects for indexing — only when something was created or changed.

    `include_documentation` True / False adds / removes the types' linked
    documentation (`hasKGDocumentContent` through `Edge_hasKGEdge`) in their
    search text, on every kgtype mapping; None leaves it as it is.

    Mappings with no FTS weights get `DEFAULT_WEIGHTS` (`_ensure_default_weights`),
    and the types are re-queued so their stored rows pick them up. The
    KGEntityType / KGFrameType mappings older versions created are removed
    (`remove_redundant_type_mappings`); the types are re-queued only if one of
    them indexed different text from the base mapping.

    Returns `{created, documentation_changed, weights_changed,
    type_mappings_removed, before, after, queued}`; raises on failure (nothing is kept: the transaction rolls back).
    """
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                           f"vg:kgtype_search_setup:{space_id}")
        before = await kgtype_search_status(conn, space_id)
        created = False
        if not before["ready"]:
            if not await ensure_kgtype_index(conn, space_id):
                raise RuntimeError(f"could not create the {KGTYPE_INDEX_NAME} vector index")
            if not await ensure_kgtype_fts_index(conn, space_id):
                raise RuntimeError(f"could not create the {KGTYPE_INDEX_NAME} FTS index")
            if not await ensure_kgtype_mappings(conn, space_id):
                raise RuntimeError(f"could not create the {KGTYPE_INDEX_NAME} search mappings")
            created = True
        doc_changed = False
        if include_documentation is not None:
            doc_changed = await _set_documentation(conn, space_id, include_documentation)
        # Spaces set up before field weighting get the default weights here.
        weights_changed = await _ensure_default_weights(conn, space_id) > 0
        removed = await remove_redundant_type_mappings(conn, space_id)
        after = await kgtype_search_status(conn, space_id)
        if not after["ready"]:
            raise RuntimeError(f"KG type search incomplete after setup: {after}")
        queued = 0
        if created or doc_changed or weights_changed or removed["text_changed"]:
            queued = await _enqueue_existing_types(conn, space_id)
    if doc_changed:
        from vitalgraph.vectorization.kgtype_documentation import forget
        forget(space_id)
    return {"created": created, "documentation_changed": doc_changed,
            "weights_changed": weights_changed,
            "type_mappings_removed": removed["removed"],
            "before": before, "after": after, "queued": queued}
