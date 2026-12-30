"""
PostgreSQL schema for the sparql_sql backend.

Defines DDL for:
- Admin tables: install, space, graph, user, process, agent registry
- Per-space data tables: term, rdf_quad, datatype
- Per-space auxiliary tables: rdf_pred_stats, rdf_stats, edge
- Indexes optimized for the V2 SPARQL-to-SQL pipeline
- Standard XSD datatype seed data

Unlike the archived hybrid backend (which relied on an external store for query
indexing), this backend queries PostgreSQL directly, so proper indexes
on term and rdf_quad are essential.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from .sort_value_key import VALUE_KEY_COLUMN, value_key_column_sql
from .uri_limit import uri_limit_constraint_sql
from .space_names import space_prefix
from .trgm_pending import index_definition_sql as trgm_index_definition_sql

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Standard XSD datatypes (seeded into {space_id}_datatype on creation)
# ---------------------------------------------------------------------------

STANDARD_DATATYPES: List[Tuple[str, str]] = [
    ('http://www.w3.org/2001/XMLSchema#string', 'string'),
    ('http://www.w3.org/2001/XMLSchema#boolean', 'boolean'),
    ('http://www.w3.org/2001/XMLSchema#decimal', 'decimal'),
    ('http://www.w3.org/2001/XMLSchema#integer', 'integer'),
    ('http://www.w3.org/2001/XMLSchema#double', 'double'),
    ('http://www.w3.org/2001/XMLSchema#float', 'float'),
    ('http://www.w3.org/2001/XMLSchema#date', 'date'),
    ('http://www.w3.org/2001/XMLSchema#time', 'time'),
    ('http://www.w3.org/2001/XMLSchema#dateTime', 'dateTime'),
    ('http://www.w3.org/2001/XMLSchema#long', 'long'),
    ('http://www.w3.org/2001/XMLSchema#int', 'int'),
    ('http://www.w3.org/2001/XMLSchema#short', 'short'),
    ('http://www.w3.org/2001/XMLSchema#byte', 'byte'),
    ('http://www.w3.org/2001/XMLSchema#unsignedLong', 'unsignedLong'),
    ('http://www.w3.org/2001/XMLSchema#unsignedInt', 'unsignedInt'),
    ('http://www.w3.org/2001/XMLSchema#unsignedShort', 'unsignedShort'),
    ('http://www.w3.org/2001/XMLSchema#unsignedByte', 'unsignedByte'),
    ('http://www.w3.org/2001/XMLSchema#positiveInteger', 'positiveInteger'),
    ('http://www.w3.org/2001/XMLSchema#nonNegativeInteger', 'nonNegativeInteger'),
    ('http://www.w3.org/2001/XMLSchema#negativeInteger', 'negativeInteger'),
    ('http://www.w3.org/2001/XMLSchema#nonPositiveInteger', 'nonPositiveInteger'),
    ('http://www.w3.org/2001/XMLSchema#duration', 'duration'),
    ('http://www.w3.org/2001/XMLSchema#dayTimeDuration', 'dayTimeDuration'),
    ('http://www.w3.org/2001/XMLSchema#yearMonthDuration', 'yearMonthDuration'),
    ('http://www.w3.org/2001/XMLSchema#hexBinary', 'hexBinary'),
    ('http://www.w3.org/2001/XMLSchema#base64Binary', 'base64Binary'),
    ('http://www.w3.org/2001/XMLSchema#anyURI', 'anyURI'),
    ('http://www.w3.org/2001/XMLSchema#language', 'language'),
    ('http://www.w3.org/2001/XMLSchema#normalizedString', 'normalizedString'),
    ('http://www.w3.org/2001/XMLSchema#token', 'token'),
    ('http://www.w3.org/2001/XMLSchema#gYear', 'gYear'),
    ('http://www.w3.org/2001/XMLSchema#gMonth', 'gMonth'),
    ('http://www.w3.org/2001/XMLSchema#gDay', 'gDay'),
    ('http://www.w3.org/2001/XMLSchema#gYearMonth', 'gYearMonth'),
    ('http://www.w3.org/2001/XMLSchema#gMonthDay', 'gMonthDay'),
    ('http://www.w3.org/1999/02/22-rdf-syntax-ns#XMLLiteral', 'XMLLiteral'),
    ('http://www.w3.org/1999/02/22-rdf-syntax-ns#HTML', 'HTML'),
    ('http://www.w3.org/1999/02/22-rdf-syntax-ns#langString', 'langString'),
    # Geo datatypes (OGC GeoSPARQL + VitalSigns)
    ('http://www.opengis.net/ont/geosparql#wktLiteral', 'wktLiteral'),
    ('http://vital.ai/ontology/vital-core#geoLocation', 'geoLocation'),
]


def numeric_datatype_ids() -> str:
    """Comma-separated datatype_ids for the XSD numeric types, in emit order.

    Mirrors `EmitContext.dt_ids_for_uris(_NUMERIC_DATATYPES)`, which preserves
    the order of the URI list it is given. The order is not cosmetic: the id
    list becomes an array constant inside the indexed expression, so a
    differently-ordered list produces a different expression tree and the
    partial index below stops matching the push-down's predicate — silently.
    """
    from .emit_bgp import _NUMERIC_DATATYPES
    ids = {uri: i for i, (uri, _n) in enumerate(STANDARD_DATATYPES, start=1)}
    return ", ".join(str(ids[u]) for u in _NUMERIC_DATATYPES if u in ids)


NUMERIC_TERM_COLUMN = "num_val"


def _edge_types_ddl(enabled: bool = False) -> str:
    from .sync_edge_table import EDGE_TYPES_DDL, EDGE_TYPES_ENABLED_DDL
    return EDGE_TYPES_ENABLED_DDL if enabled else EDGE_TYPES_DDL
#: The non-key columns of the edge endpoint indexes: with the two endpoints,
#: the whole edge row.
EDGE_ENDPOINT_INCLUDE = "(context_uuid, edge_uuid, edge_type_uuid)"
DATETIME_TERM_COLUMN = "dt_val"


def datetime_datatype_ids() -> str:
    """Comma-separated datatype_ids for xsd:dateTime and xsd:date, in emit order.

    Mirrors ``EmitContext.dt_ids_for_uris(_DATETIME_DATATYPES)``. The order is
    part of the generated column's expression tree, so it must match the emit
    side exactly for the index to be usable.
    """
    from .emit_bgp import _DATETIME_DATATYPES
    ids = {uri: i for i, (uri, _n) in enumerate(STANDARD_DATATYPES, start=1)}
    return ", ".join(str(ids[u]) for u in _DATETIME_DATATYPES if u in ids)


def numeric_term_column() -> str:
    """The generated column that makes numeric range push-down estimable.

    A STORED generated column, deliberately, rather than an index on the
    equivalent expression. PostgreSQL does not consult statistics for an
    indexed *expression* when estimating this predicate: measured on a
    10.4M-term space the estimate was 3,489,209 rows against 99 actual —
    exactly 1/3 of the table, the hardcoded default for a comparison it cannot
    estimate. Raising the statistics target built an 88-bucket histogram that
    nothing read. This is not a partial-vs-full index issue; no expression
    index's statistics were used.

    An ordinary column gets ordinary statistics. Measured after the change:
    n_distinct -0.00012 (~1,256 distinct, correct), null_frac 0.9999
    (correct), estimate 160 against 99 actual. That accuracy is what lets the
    planner drive from the selective term leaf instead of hashing the whole
    entity population — 36,483 buffers/470ms became 7,802/57ms, and cost per
    matched row fell to 53.8 against an equality baseline of 52.0.

    Cost: one numeric column per term row, NULL for the ~96% that are not
    numeric literals. On an existing space `ALTER TABLE ... ADD COLUMN ...
    STORED` rewrites the table — 3m16s for 10.4M rows.
    """
    from .sql_type_generation import numeric_term_expr
    expr = numeric_term_expr(numeric_datatype_ids())
    return (f"{NUMERIC_TERM_COLUMN} NUMERIC "
            f"GENERATED ALWAYS AS ({expr}) STORED")


def datetime_term_column() -> str:
    """The generated column that makes datetime range push-down estimable.

    Same purpose as num_val, reached differently. A CAST cannot be used here —
    it is not immutable — so this leans on `vitalgraph_iso_to_utc`, which
    assembles the timestamp from parsed components and therefore is. See
    sparql_sql_admin._VITALGRAPH_ISO_TO_UTC_DDL.

    Being a generated column rather than one the write path maintains is the
    point: it cannot drift. The alternative was an ordinary column set on
    insert, which is the shape of every derived-data defect in this codebase
    (issues/041, 043, and an edge table that was 25% incomplete in production).

    Cost: one timestamp per term row, NULL for every term that is not a date
    literal. Adding it to an existing space rewrites the table, so it belongs
    in a migration.
    """
    from .sql_type_generation import datetime_term_expr
    expr = datetime_term_expr(datetime_datatype_ids())
    return (f"{DATETIME_TERM_COLUMN} TIMESTAMP "
            f"GENERATED ALWAYS AS ({expr}) STORED")


def numeric_term_index_sql(space_id: str, term_table: str) -> str:
    """Partial expression index for numeric range push-down (issues/040 W4).

    Without it the semi-join the push-down emits has to scan the term table by
    value. Measured on sp_lead_synth (1.05M terms, `MQLRating >= 99.9`, 16
    matches): 24,575 buffers before, 4,396 after, for a **48 kB** index.

    NOT partial, and that is deliberate — an earlier version was.

    PostgreSQL collects statistics for an indexed *expression* only from a
    NON-partial expression index. A partial one is 48 kB instead of 23 MB on a
    1.05M-term space, but leaves the planner with no idea what the expression
    selects: it estimated 350,288 rows against 99 actual. At that estimate a
    server with room to hash the imagined 350k rows chooses a hash semi-join
    over a full term-table scan and never touches the index — measured 183,388
    buffers, against 1,325 once the statistics existed, a 138x difference on
    identical data.

    The plan choice was therefore config-dependent: the same query used the
    index on a small-work_mem instance and ignored it on a larger one. An index
    exists to make the plan good, so paying 23 MB to make the planner reliably
    choose it is the right trade.

    This index is inert on its own. It only pays off in combination with the
    push-down (W2) that creates a value-ordered scan for it to serve; before
    that, the range predicate was applied above the join and never touched the
    term table by value at all.
    """
    from .sql_type_generation import numeric_term_expr
    expr = numeric_term_expr(numeric_datatype_ids())
    return (f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_term_num "
            f"ON {term_table} (({expr}))")


# PostgreSQL truncates any identifier longer than this to NAMEDATALEN-1 bytes.
# It does not warn and it does not fail: the object is created under the
# truncated name, so it enforces correctly while every lookup by the intended
# name misses it.
#
# That is not hypothetical here. `{space}_segmentation_jobs_one_active_per_document_idx`
# is 66 bytes for a 20-character space id, so the index existed under a
# truncated name and the schema-completeness check could not find it. It fit
# production's shorter ids, so only a test space surfaced it.
_log = logging.getLogger(__name__)

PG_MAX_IDENTIFIER_BYTES = 63

_IDENT_RE = re.compile(
    r"(?:CREATE|ALTER|DROP)\s+(?:UNIQUE\s+)?(?:INDEX|TABLE)\s+"
    # `\w+`, which is Unicode-aware in Python, NOT `[A-Za-z0-9_]+`. An
    # identifier containing non-ASCII is exactly where the byte-versus-character
    # distinction bites — 40 accented characters are 80 bytes — so an
    # ASCII-only pattern would skip the very names most likely to overflow.
    r"(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\"?(\w+)\"?")


def mapping_key_index_sql(space_id: str) -> List[str]:
    """Unique (index_name, mapping_type, type_uri) on the search and fuzzy mapping
    tables, a NULL type_uri counting as one value.

    That triple is a mapping's identity: search-text resolution picks ONE row per
    triple (the lowest mapping_id, `search_text_builder.RESOLVE_SEARCH_MAPPING_SQL`)
    and config apply matches on it. A second row was unreachable (search) or a
    silent extra scope (fuzzy), so creates return the existing mapping instead,
    and this index makes that hold under concurrent creates. Existing spaces:
    `scripts/migrate_mapping_key_unique.py` (merges duplicates first).
    """
    p = space_prefix(space_id)
    return [
        f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{p}_search_mapping_key "
        f"ON {p}_search_mapping (index_name, mapping_type, COALESCE(type_uri, ''))",
        f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{p}_fuzzy_mapping_key "
        f"ON {p}_fuzzy_mapping (index_name, mapping_type, COALESCE(type_uri, ''))",
    ]


def identifiers_in(statements) -> List[str]:
    """Every table/index identifier the given DDL statements name."""
    out: List[str] = []
    for stmt in statements or []:
        out.extend(m.group(1) for m in _IDENT_RE.finditer(stmt))
    return out


def split_by_identifier_fit(statements, context: str = ""):
    """`(ok, rejected)` — statements whose identifiers all fit, and those that do not.

    PER STATEMENT, which is the whole point. `assert_identifiers_fit` is
    all-or-nothing over a list, and used on a space's index DDL that means ONE
    over-long name denies the space EVERY index it could legally have. Measured
    on `space_lead_dataset_test` (`issues/196`): one 65-byte name on
    `document_segmentation_config` left the space with 1 index where a healthy
    one has 7, including six `frame_slot` indexes of 34-42 bytes that fit
    comfortably. The cost is the frame-slot collapse, permanently.

    The REFUSAL itself is right and is kept: PostgreSQL truncates silently, so
    the object is created under a shortened name and every lookup by the name it
    was asked for misses it. What changes is the blast radius.

    Collisions among the SURVIVORS are still fatal, via `assert_identifiers_fit`
    below. Dropping the over-long statements cannot create a collision — an
    over-long name is the only kind that truncates — so what remains is either
    clean or was already colliding on its own terms.

    `rejected` is `(statement, [over-long names])`. Callers must report it;
    returning fewer indexes silently is the same class of defect as truncating
    silently, just one level up.
    """
    ok, rejected = [], []
    for stmt in statements or []:
        over = [n for n in identifiers_in([stmt])
                if len(n.encode("utf-8")) > PG_MAX_IDENTIFIER_BYTES]
        if over:
            rejected.append((stmt, over))
        else:
            ok.append(stmt)
    assert_identifiers_fit(ok, context)
    return ok, rejected


def assert_identifiers_fit(statements, context: str = "") -> None:
    """Raise if any generated identifier would exceed PostgreSQL's byte limit.

    REFUSES RATHER THAN WARNS, deliberately. PostgreSQL truncates silently: the
    object is created under a shortened name, enforces correctly, and every
    lookup by the name it was asked for misses it. A unique index went missing
    from the schema-completeness check exactly that way, and a warning would
    leave the next one to be found the same way — by something breaking.

    Collision gets its own message because it is worse still: two names sharing
    their first 63 bytes mean one object cannot be created at all, and which one
    loses depends on statement order.

    Checked at GENERATION time, before any DDL reaches the database.

    Byte length, not character count — NAMEDATALEN is a byte budget, and a
    non-ASCII identifier costs more than it looks.
    """
    names = identifiers_in(statements)
    over = [n for n in names if len(n.encode("utf-8")) > PG_MAX_IDENTIFIER_BYTES]
    if not over:
        return

    where = f" for {context}" if context else ""
    truncated = [n.encode("utf-8")[:PG_MAX_IDENTIFIER_BYTES].decode("utf-8", "ignore")
                 for n in names]
    collisions = sorted({t for t in truncated if truncated.count(t) > 1})
    if collisions:
        raise ValueError(
            f"generated identifiers COLLIDE after PostgreSQL truncates them to "
            f"{PG_MAX_IDENTIFIER_BYTES} bytes{where}: {collisions[:3]}. One of "
            f"the objects sharing each name cannot be created, and which one "
            f"loses depends on statement order.")

    worst = max(len(n.encode("utf-8")) for n in over)
    raise ValueError(
        f"{len(over)} generated identifier(s){where} exceed PostgreSQL's "
        f"{PG_MAX_IDENTIFIER_BYTES}-byte limit and would be SILENTLY TRUNCATED: "
        f"{sorted(over, key=len, reverse=True)[:3]}. Shorten the space id by "
        f"{worst - PG_MAX_IDENTIFIER_BYTES} byte(s); the longest this schema "
        f"supports is {max_space_id_bytes()}.")


def quad_po_statistics_sql(space_id: str, quad_table: str) -> str:
    """Exactly one (predicate_uuid, object_uuid) extended-statistics object on
    the quad table, named for the space's CURRENT prefix, at target 1000.

    Reconciles rather than creates, because this DDL is replayed on existing
    spaces (`ensure_space_indexes.py`, the schema migrations) and a space
    created before storage keys carries the object under its id-based name
    (`stat_<space id>_quad_po`) on a keyed table. `CREATE STATISTICS IF NOT
    EXISTS stat_<key>_quad_po` on such a space created a SECOND object on the
    same columns, and every ANALYZE then built both 1,000-entry MCV lists on
    the biggest table (found 2026-10-28: 26 old-named objects and one
    duplicate on the vg test stack). Matched by table and columns, not by
    name: an old-named object is renamed, a duplicate dropped, and one is
    created only when the table has none.
    """
    name = f"stat_{space_prefix(space_id)}_quad_po"
    return f"""DO $vg_stat$
DECLARE
    rel oid := '{quad_table}'::regclass;
    cols int2vector;
    keep text;
    other record;
BEGIN
    SELECT string_agg(a.attnum::text, ' ' ORDER BY a.attnum)::int2vector INTO cols
      FROM pg_attribute a
     WHERE a.attrelid = rel AND a.attname IN ('predicate_uuid', 'object_uuid');
    SELECT stxname INTO keep FROM pg_statistic_ext
     WHERE stxrelid = rel AND stxkeys = cols
     ORDER BY (stxname = '{name}') DESC, stxname LIMIT 1;
    FOR other IN SELECT stxname FROM pg_statistic_ext
                  WHERE stxrelid = rel AND stxkeys = cols AND stxname <> keep LOOP
        EXECUTE format('DROP STATISTICS %I', other.stxname);
    END LOOP;
    -- The name held by ANOTHER table's object (one a re-key stranded under
    -- this prefix): that object is misnamed for its own table. It takes its
    -- table's name, or is dropped when its table already has that one.
    FOR other IN SELECT s.stxname, c.relname FROM pg_statistic_ext s
                   JOIN pg_class c ON c.oid = s.stxrelid
                  WHERE s.stxname = '{name}' AND s.stxrelid <> rel LOOP
        IF other.relname LIKE '%\\_rdf\\_quad'
           AND NOT EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxname =
                 'stat_' || left(other.relname, -length('_rdf_quad')) || '_quad_po') THEN
            EXECUTE format('ALTER STATISTICS %I RENAME TO %I', other.stxname,
                 'stat_' || left(other.relname, -length('_rdf_quad')) || '_quad_po');
        ELSE
            EXECUTE format('DROP STATISTICS %I', other.stxname);
        END IF;
    END LOOP;
    IF keep IS NULL THEN
        EXECUTE 'CREATE STATISTICS {name} (mcv, ndistinct) '
                'ON predicate_uuid, object_uuid FROM {quad_table}';
    ELSIF keep <> '{name}' THEN
        EXECUTE format('ALTER STATISTICS %I RENAME TO {name}', keep);
    END IF;
    EXECUTE 'ALTER STATISTICS {name} SET STATISTICS 1000';
END
$vg_stat$"""


def max_space_id_bytes() -> int:
    """The longest space id the schema can name objects for.

    Derived from the schema rather than asserted, so it stays true when a suffix
    changes — which it has. It was bounded by
    `{space}_document_segmentation_config_doc_type_idx` at 42 bytes of suffix,
    giving a ceiling of 21; shortening that name and its four `segmentation_jobs`
    siblings (`issues/196`) moved the bound to the TABLE name
    `{space}_document_segmentation_config` at 29, so the ceiling is now 34.

    Note the bound is a TABLE now, not an index. Anything measuring this over
    `create_space_indexes_sql` alone will disagree with it by 6 bytes.
    """
    # A ONE-CHARACTER probe, deliberately. A long one would trip
    # `assert_identifiers_fit` inside the generators this calls — the measurement
    # would be blocked by the rule it exists to describe. Subtracting the probe
    # leaves the fixed part of each name, wherever the space id sits in it.
    probe = "x"
    longest_suffix = max(
        (len(n) - len(probe) for n in identifiers_in(
            SparqlSQLSchema().create_space_indexes_sql(probe)
            + SparqlSQLSchema().create_space_tables_sql(probe))),
        default=0)
    return PG_MAX_IDENTIFIER_BYTES - longest_suffix


#: `space.storage_key` (see `space_names`). Nullable until every space has been
#: given one; set once, by the allocator or the re-key, and never changed. The
#: same clause is added to existing databases by
#: `scripts/migrate_space_storage_key.py`.
STORAGE_KEY_COLUMN_SQL = (
    "storage_key VARCHAR(16) "
    "CONSTRAINT space_storage_key_uq UNIQUE "
    "CONSTRAINT space_storage_key_shape CHECK (storage_key ~ '^[a-z2-7]{8}$')")


class SparqlSQLSchema:
    """
    PostgreSQL schema for the sparql_sql backend.

    Owns all DDL for this backend:
    - Admin tables: install, space, graph, user, process, agent registry
    - Per-space data tables: term, rdf_quad, datatype
    - Per-space auxiliary tables: rdf_pred_stats, rdf_stats, edge, frame_entity
    """

    # ==================================================================
    # Admin tables
    # ==================================================================

    ADMIN_TABLE_DDL: List[Tuple[str, str]] = [
        ("install", '''
            CREATE TABLE IF NOT EXISTS install (
                id SERIAL PRIMARY KEY,
                install_datetime TIMESTAMP,
                update_datetime TIMESTAMP,
                active BOOLEAN,
                vitalgraph_version VARCHAR(64),
                git_commit VARCHAR(40),
                deployed_datetime TIMESTAMP
            )
        '''),
        ("space", '''
            CREATE TABLE IF NOT EXISTS space (
                space_id VARCHAR(255) PRIMARY KEY,
                space_name VARCHAR(255),
                space_description TEXT,
                tenant VARCHAR(255),
                update_time TIMESTAMP,
        ''' + STORAGE_KEY_COLUMN_SQL + '''
            )
        '''),
        ("graph", '''
            CREATE TABLE IF NOT EXISTS graph (
                graph_id SERIAL PRIMARY KEY,
                space_id VARCHAR(255) NOT NULL,
                graph_uri VARCHAR(500),
                graph_name VARCHAR(255),
                created_time TIMESTAMP,
                FOREIGN KEY (space_id) REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                UNIQUE (space_id, graph_uri)
            )
        '''),
        ('"user"', '''
            CREATE TABLE IF NOT EXISTS "user" (
                user_id SERIAL PRIMARY KEY,
                username VARCHAR(255) UNIQUE NOT NULL,
                password VARCHAR(255),
                password_hash VARCHAR(255),
                email VARCHAR(255),
                full_name VARCHAR(255),
                role VARCHAR(50) NOT NULL DEFAULT 'user',
                is_active BOOLEAN NOT NULL DEFAULT true,
                token_version INTEGER NOT NULL DEFAULT 0,
                tenant VARCHAR(255),
                created_time TIMESTAMPTZ DEFAULT now(),
                last_login TIMESTAMPTZ,
                update_time TIMESTAMP
            )
        '''),
        ("user_space_access", '''
            CREATE TABLE IF NOT EXISTS user_space_access (
                user_id INTEGER NOT NULL REFERENCES "user"(user_id) ON DELETE CASCADE,
                -- FK ADDED FOR `issues/232`. This table had NO foreign key on
                -- space_id, so unlike the eleven tables that do, it would not
                -- REJECT a rename that forgot it — it would silently keep rows
                -- pointing at an id nobody uses, which is a silent revocation of
                -- every user's access to the renamed space. The one failure in
                -- that issue that is both invisible and security-relevant.
                --
                -- ON UPDATE CASCADE so `UPDATE space SET space_id` carries the
                -- grants along, which is what makes the rename a catalogue
                -- operation rather than a repoint-everything-by-hand one.
                space_id VARCHAR(255) NOT NULL
                    REFERENCES space(space_id)
                    ON DELETE CASCADE ON UPDATE CASCADE,
                access_level VARCHAR(2) NOT NULL CHECK (access_level IN ('rw', 'r')),
                granted_by VARCHAR(255),
                granted_time TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (user_id, space_id)
            )
        '''),
        ("process", '''
            CREATE TABLE IF NOT EXISTS process (
                process_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                process_type VARCHAR(64) NOT NULL,
                process_subtype VARCHAR(128),
                status VARCHAR(32) NOT NULL DEFAULT 'pending',
                instance_id VARCHAR(128),
                started_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ,
                progress_percent REAL DEFAULT 0.0,
                progress_message TEXT,
                error_message TEXT,
                result_details JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        '''),
        # --- Agent Registry tables ---
        ("agent_type", '''
            CREATE TABLE IF NOT EXISTS agent_type (
                type_id SERIAL PRIMARY KEY,
                type_key VARCHAR(500) UNIQUE NOT NULL,
                type_label VARCHAR(255) NOT NULL,
                type_description TEXT,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        '''),
        ("agent", '''
            CREATE TABLE IF NOT EXISTS agent (
                agent_id VARCHAR(50) PRIMARY KEY,
                agent_type_id INTEGER NOT NULL REFERENCES agent_type(type_id),
                entity_id VARCHAR(50),
                agent_name VARCHAR(500) NOT NULL,
                agent_uri VARCHAR(500) UNIQUE NOT NULL,
                description TEXT,
                version VARCHAR(50),
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                protocol_format_uri VARCHAR(500),
                auth_service_uri VARCHAR(500),
                auth_service_config JSONB DEFAULT '{}',
                capabilities JSONB DEFAULT '[]',
                metadata JSONB DEFAULT '{}',
                protocol_config JSONB DEFAULT '{}',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                created_by VARCHAR(255),
                notes TEXT
            )
        '''),
        ("agent_endpoint", '''
            CREATE TABLE IF NOT EXISTS agent_endpoint (
                endpoint_id SERIAL PRIMARY KEY,
                agent_id VARCHAR(50) NOT NULL REFERENCES agent(agent_id) ON DELETE CASCADE,
                endpoint_uri VARCHAR(500) NOT NULL,
                endpoint_url VARCHAR(1000) NOT NULL,
                protocol VARCHAR(20) NOT NULL DEFAULT 'websocket',
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                transport_config JSONB DEFAULT '{}',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                notes TEXT,
                UNIQUE (agent_id, endpoint_uri)
            )
        '''),
        ("agent_function", '''
            CREATE TABLE IF NOT EXISTS agent_function (
                function_id SERIAL PRIMARY KEY,
                agent_id VARCHAR(50) NOT NULL REFERENCES agent(agent_id) ON DELETE CASCADE,
                function_uri VARCHAR(500) NOT NULL,
                function_name VARCHAR(255) NOT NULL,
                description TEXT,
                parameters JSONB DEFAULT '{}',
                output_schema JSONB DEFAULT '{}',
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                notes TEXT
            )
        '''),
        ("agent_change_log", '''
            CREATE TABLE IF NOT EXISTS agent_change_log (
                log_id BIGSERIAL PRIMARY KEY,
                agent_id VARCHAR(50) REFERENCES agent(agent_id) ON DELETE SET NULL,
                change_type VARCHAR(50) NOT NULL,
                change_detail JSONB,
                changed_by VARCHAR(255),
                comment TEXT,
                created_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
        '''),
        ("backfill_state", '''
            CREATE TABLE IF NOT EXISTS backfill_state (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                graph_uri TEXT NOT NULL,
                completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                quad_inserts BIGINT,
                stats_reset TIMESTAMPTZ,
                PRIMARY KEY (space_id, graph_uri)
            )
        '''),
        # Whether an `rdf:type` constraint can be answered by the derived type
        # column, decided OFF the query path.
        #
        # `edge_type_agreement` asks this per query under a 250 ms budget. On a
        # large space the question costs two MINUTES to answer — measured on
        # production at 122,488 ms for the frame form, scanning 3,007,724 mirror
        # rows against 7,143,296 type quads — so it always timed out and the
        # optimisation never fired, while every query paid the budget plus a
        # `count(*)` over millions of rows to re-derive the same "I don't know".
        #
        # It is a per-SPACE data property that changes only on write, so it
        # belongs here: computed by the maintenance job, which can afford two
        # minutes, and read for free.
        #
        # `change_token` is what makes a stored TRUE safe to use. It is a cheap
        # catalog+statistics reading of the source table (tuple churn plus
        # relfilenode), taken at compute time; a reader compares it against the
        # table's CURRENT token and treats any difference as unknown. That keeps
        # the dangerous direction — absorbing when the types have since stopped
        # agreeing — impossible without paying for a scan, because the token
        # costs a catalog read rather than a count. A statistics reset or a
        # TRUNCATE moves the token too, and both resolve to "unknown", which is
        # the conservative answer.
        #
        # `agrees` is nullable and NULL means KNOWN-UNKNOWN: the job ran and
        # could not decide. That is distinct from an absent row, which means the
        # job has not looked yet. Both are read as "do not absorb"; they differ
        # only in what they tell an operator.
        ("type_agreement", '''
            CREATE TABLE IF NOT EXISTS type_agreement (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                kind VARCHAR(16) NOT NULL,
                predicate_uri TEXT NOT NULL,
                agrees BOOLEAN,
                change_token TEXT NOT NULL,
                source_rows BIGINT,
                computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                compute_ms INTEGER,
                PRIMARY KEY (space_id, kind, predicate_uri)
            )
        '''),
        # Whether {space}_entity_slot_sort is COMPLETE for an entity type.
        #
        # `fast_slot_filter` needs this and cannot compute it inline: measured on
        # a 53M-quad space, the quad-side count is 31ms but
        # `count(DISTINCT entity_uuid)` over the slot-sort table is 5,677ms.
        #
        # It exists because the failure mode is ASYMMETRIC. A short table makes a
        # SORT mis-order a page; it makes a FILTER return a subset that looks
        # like a complete answer. `issues/149` measured a production type at
        # 1.05% while its drift probe reported converged, so "it is probably
        # fine" is not a defensible default.
        #
        # Written by the maintenance coverage probe, which already computes both
        # numbers. `complete` is stored rather than derived at read time so a
        # reader never has to know how the two counts were obtained.
        # Whether a space's `{space}_edge.edge_type_uuid` is known to equal
        # every edge's vitaltype (`issues/293`, `sync_edge_table`). Marked when
        # clean_gen = dirty_gen: a write that may change an edge's vitaltype
        # without keeping the column in step bumps dirty_gen in its own
        # transaction, and a reconcile sets clean_gen to the dirty_gen it
        # started from. A new space starts marked; an existing one is marked by
        # `scripts/migrate_edge_types_maintained.py`. Read by the generator and
        # re-checked by the executor in the query's own snapshot.
        ("edge_type_maintained", _edge_types_ddl()),
        ("edge_type_maintenance_enabled", _edge_types_ddl(enabled=True)),
        ("slot_sort_coverage", '''
            CREATE TABLE IF NOT EXISTS slot_sort_coverage (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                entity_type_uuid UUID NOT NULL,
                entities_in_table BIGINT NOT NULL,
                entities_of_type BIGINT NOT NULL,
                complete BOOLEAN NOT NULL,
                verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (space_id, entity_type_uuid)
            )
        '''),
        # `issues/167`. The BLOCK-LIST that replaces reading `slot_sort_coverage`
        # as an allow-list.
        #
        # A row means "this space, or this type within it, is KNOWN TO BE AT
        # RISK right now" — an operation is in flight that makes the derived
        # table disagree with the quads, or a shortfall was found and a job is
        # converging on it. ABSENCE MEANS SERVE.
        #
        # That is the inversion. Read as an allow-list, absence meant DECLINE,
        # and absence is the common case: nine spaces measured with complete,
        # correct tables were served by the slow path purely because no row
        # existed. Read as a block-list those nine need no row at all.
        #
        # NULL `entity_type_uuid` blocks the WHOLE SPACE, which is what a restore
        # or a full resync needs — it invalidates every type at once and does not
        # know their uuids at the moment it starts. `NULLS NOT DISTINCT` makes
        # that a real unique key rather than one that admits duplicates.
        ("slot_sort_block", '''
            CREATE TABLE IF NOT EXISTS slot_sort_block (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                entity_type_uuid UUID,
                reason TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE NULLS NOT DISTINCT (space_id, entity_type_uuid)
            )
        '''),
        # The `entity_prop_sort` gate. Same block-list semantics as
        # `slot_sort_block` above -- a row means KNOWN TO BE AT RISK, absence
        # means SERVE -- for the reason `issues/167` measured: read as an
        # allow-list, absence meant DECLINE, and absence is the common case.
        #
        # PER-TYPE ONLY, and that asymmetry is deliberate. A WHOLE-SPACE block
        # (NULL entity_type_uuid in `slot_sort_block`) is taken by restore and
        # resync -- `resync_all.py`, `bulk_export.py` -- and those events
        # invalidate every derived table in the space, this one included. So the
        # prop-sort gate reads BOTH: a whole-space row in `slot_sort_block` OR a
        # type row here. That way a new restore path cannot block one derived
        # table and forget the other; there is no second site to remember.
        #
        # What stays separate is convergence. A shortfall in the slot table says
        # nothing about this one, so a per-type block released as one converges
        # must not un-gate the other.
        ("prop_sort_block", '''
            CREATE TABLE IF NOT EXISTS prop_sort_block (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                -- NULLABLE, meaning "the whole space". It was NOT NULL, on the
                -- theory that a whole-space block could be borrowed from
                -- `slot_sort_block`. That was wrong in one direction: READING
                -- that table is right, because a restore invalidates every
                -- derived table at once, but WRITING it is not. A prop-sort
                -- rebuild says nothing about `entity_slot_sort`, and taking a
                -- whole-space block there turned the SLOT-sort fast path off
                -- for the entire space for the length of the build -- eleven
                -- minutes on a 74.5M-quad space. A table must be able to block
                -- ITSELF.
                entity_type_uuid UUID,
                reason TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE NULLS NOT DISTINCT (space_id, entity_type_uuid)
            )
        '''),
        # Written by the maintenance coverage probe, which computes both numbers
        # anyway. Stored rather than derived at read time for the reason
        # `slot_sort_coverage` records: the quad-side count is cheap but
        # `count(DISTINCT entity_uuid)` over the derived table is seconds.
        ("prop_sort_coverage", '''
            CREATE TABLE IF NOT EXISTS prop_sort_coverage (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                entity_type_uuid UUID NOT NULL,
                entities_in_table BIGINT NOT NULL,
                entities_of_type BIGINT NOT NULL,
                complete BOOLEAN NOT NULL,
                verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (space_id, entity_type_uuid)
            )
        '''),
        ("space_analytics", '''
            CREATE TABLE IF NOT EXISTS space_analytics (
                id SERIAL PRIMARY KEY,
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                computation_time_ms INTEGER,
                analytics_json JSONB NOT NULL
            )
        '''),
        ("query_metrics", '''
            CREATE TABLE IF NOT EXISTS query_metrics (
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                bucket_start TIMESTAMPTZ NOT NULL,
                bucket_granularity VARCHAR(10) NOT NULL DEFAULT 'minute',
                endpoint VARCHAR(100) NOT NULL,
                request_count BIGINT NOT NULL DEFAULT 0,
                error_count BIGINT NOT NULL DEFAULT 0,
                total_ms BIGINT NOT NULL DEFAULT 0,
                max_ms INTEGER NOT NULL DEFAULT 0,
                p95_ms INTEGER,
                PRIMARY KEY (space_id, bucket_start, endpoint, bucket_granularity)
            )
        '''),
        ("slow_query_log", '''
            CREATE TABLE IF NOT EXISTS slow_query_log (
                id BIGSERIAL PRIMARY KEY,
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                endpoint VARCHAR(100) NOT NULL,
                duration_ms INTEGER NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                metadata JSONB
            )
        '''),
        ("import_export_job", '''
            CREATE TABLE IF NOT EXISTS import_export_job (
                job_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                job_type TEXT NOT NULL CHECK (job_type IN ('import', 'export')),
                space_id VARCHAR(255) NOT NULL REFERENCES space(space_id) ON DELETE CASCADE ON UPDATE CASCADE,
                graph_uri TEXT,
                status TEXT NOT NULL DEFAULT 'created'
                    CHECK (status IN ('created','pending','running','completed','failed','cancelled')),
                mode TEXT NOT NULL DEFAULT 'append'
                    CHECK (mode IN ('append', 'replace')),
                progress_pct REAL NOT NULL DEFAULT 0,
                records_done BIGINT NOT NULL DEFAULT 0,
                records_total BIGINT,
                file_s3_key TEXT,
                file_name TEXT,
                file_size BIGINT,
                file_format TEXT,
                config JSONB,
                checkpoint_offset BIGINT DEFAULT 0,
                checkpoint_batch INT DEFAULT 0,
                error_message TEXT,
                log_entries JSONB DEFAULT '[]'::jsonb,
                created_by TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                started_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        '''),
    ]

    ADMIN_TABLE_NAMES: List[str] = [name.strip('"') for name, _ in ADMIN_TABLE_DDL]

    ADMIN_INDEX_DDL: List[str] = [
        # Core admin indexes
        "CREATE INDEX IF NOT EXISTS idx_space_tenant ON space(tenant)",
        "CREATE INDEX IF NOT EXISTS idx_space_update_time ON space(update_time)",
        "CREATE INDEX IF NOT EXISTS idx_graph_space_id ON graph(space_id)",
        "CREATE INDEX IF NOT EXISTS idx_graph_uri ON graph(graph_uri)",
        'CREATE INDEX IF NOT EXISTS idx_user_tenant ON "user"(tenant)',
        'CREATE INDEX IF NOT EXISTS idx_user_username ON "user"(username)',
        "CREATE INDEX IF NOT EXISTS idx_process_type_status ON process(process_type, status)",
        "CREATE INDEX IF NOT EXISTS idx_process_created ON process(created_at DESC)",
        # Agent registry indexes
        "CREATE INDEX IF NOT EXISTS idx_agent_type_id ON agent(agent_type_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_entity ON agent(entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_name ON agent(agent_name)",
        "CREATE INDEX IF NOT EXISTS idx_agent_uri ON agent(agent_uri)",
        "CREATE INDEX IF NOT EXISTS idx_agent_status ON agent(status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_protocol ON agent(protocol_format_uri)",
        "CREATE INDEX IF NOT EXISTS idx_agent_auth_service ON agent(auth_service_uri)",
        "CREATE INDEX IF NOT EXISTS idx_agent_created ON agent(created_time)",
        "CREATE INDEX IF NOT EXISTS idx_agent_ep_agent ON agent_endpoint(agent_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_ep_uri ON agent_endpoint(agent_id, endpoint_uri)",
        "CREATE INDEX IF NOT EXISTS idx_agent_ep_protocol ON agent_endpoint(protocol)",
        "CREATE INDEX IF NOT EXISTS idx_agent_ep_status ON agent_endpoint(status)",
        "CREATE INDEX IF NOT EXISTS idx_agent_log_agent ON agent_change_log(agent_id)",
        "CREATE INDEX IF NOT EXISTS idx_agent_log_type ON agent_change_log(change_type)",
        "CREATE INDEX IF NOT EXISTS idx_agent_log_time ON agent_change_log(created_time)",
        # Space analytics indexes
        "CREATE INDEX IF NOT EXISTS idx_space_analytics_space ON space_analytics(space_id)",
        "CREATE INDEX IF NOT EXISTS idx_space_analytics_latest ON space_analytics(space_id, computed_at DESC)",
        # Query metrics indexes
        "CREATE INDEX IF NOT EXISTS idx_query_metrics_time ON query_metrics(bucket_start DESC)",
        "CREATE INDEX IF NOT EXISTS idx_query_metrics_space_gran ON query_metrics(space_id, bucket_granularity, bucket_start DESC)",
        # Slow query log indexes
        "CREATE INDEX IF NOT EXISTS idx_slow_query_space_time ON slow_query_log(space_id, recorded_at DESC)",
        # Import/export job indexes
        "CREATE INDEX IF NOT EXISTS idx_iej_space_status ON import_export_job(space_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_iej_created ON import_export_job(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_iej_type_status ON import_export_job(job_type, status)",
    ]

    ADMIN_SEED_STATEMENTS: List[str] = [
        # Install record
        "INSERT INTO install (install_datetime, update_datetime, active) "
        "SELECT NOW(), NOW(), true "
        "WHERE NOT EXISTS (SELECT 1 FROM install)",
        # Default agent type
        "INSERT INTO agent_type (type_key, type_label, type_description) "
        "SELECT 'urn:vital-ai:agent-type:chat', 'Chat', 'Conversational chat agent' "
        "WHERE NOT EXISTS (SELECT 1 FROM agent_type WHERE type_key = 'urn:vital-ai:agent-type:chat')",
    ]

    # Reverse-dependency order for truncate / drop operations
    ADMIN_DROP_ORDER: List[str] = [
        'import_export_job', 'slow_query_log', 'query_metrics', 'space_analytics', 'agent_change_log', 'agent_endpoint', 'agent', 'agent_type',
        'process', 'graph', '"user"', 'space', 'install',
    ]

    # ------------------------------------------------------------------
    # Admin DDL helpers
    # ------------------------------------------------------------------

    def create_admin_tables_sql(self) -> List[str]:
        """Get SQL statements to create all admin tables."""
        return [ddl.strip() for _, ddl in self.ADMIN_TABLE_DDL]

    def create_admin_indexes_sql(self) -> List[str]:
        """Get SQL statements to create all admin table indexes."""
        return list(self.ADMIN_INDEX_DDL)

    def get_admin_seed_sql(self) -> List[str]:
        """Get SQL statements to seed initial admin data."""
        return list(self.ADMIN_SEED_STATEMENTS)

    def drop_admin_tables_sql(self) -> List[str]:
        """Get SQL statements to drop all admin tables (reverse dependency order)."""
        return [f"DROP TABLE IF EXISTS {t} CASCADE" for t in self.ADMIN_DROP_ORDER]

    def truncate_admin_tables_sql(self) -> List[str]:
        """Get SQL statements to truncate all admin tables (reverse dependency order)."""
        return [f"TRUNCATE TABLE {t} CASCADE" for t in self.ADMIN_DROP_ORDER]

    # ==================================================================
    # Per-space tables
    # ==================================================================

    # ------------------------------------------------------------------
    # Table name helpers
    # ------------------------------------------------------------------

    # Per-space tables this schema NO LONGER creates, with why. Deliberately
    # not a public list: callers ask `classify_space_table` whether a name is
    # retired rather than matching against strings of their own, so the answer
    # cannot drift from the schema that owns it.
    #
    # `scripts/migrate_drop_retired_tables.py` duplicated all of this — the
    # known suffixes, the dynamic prefixes AND the retired names — and the
    # duplicate is how a table can be "retired" in one place and live in
    # another.
    _RETIRED_TABLE_SUFFIXES: Dict[str, str] = {
        # Named two `hasKGSlotType` VALUES in its COLUMNS, so a frame schema
        # using different roles got no collapse and no warning. Replaced by
        # `frame_slot`, which carries the role as data.
        'frame_entity': 'issues/183 — superseded by frame_slot',
        'vector_mapping': 'superseded by search_mapping',
        'vector_mapping_property': 'superseded by search_mapping_property',
    }

    # One table per USER-NAMED index, so unrecognisable by construction. Any
    # sweep that drops "anything not in the schema" would destroy these.
    _DYNAMIC_TABLE_PREFIXES = ('fts_', 'vec_')

    @staticmethod
    def retired_table_sql(space_id: str) -> List[str]:
        """DROP statements for every table this schema has retired."""
        return [f"DROP TABLE IF EXISTS {space_prefix(space_id)}_{suffix} CASCADE"
                for suffix in SparqlSQLSchema._RETIRED_TABLE_SUFFIXES]

    @staticmethod
    def classify_space_table(table_name: str, space_ids) -> Dict[str, Any]:
        r"""What is this table? Ask here rather than matching names yourself.

        Returns `{space_id, suffix, role, reason}` where role is one of
        `schema`, `dynamic_index`, `retired`, `unknown`, or `foreign` when the
        name belongs to no known space.

        ATTRIBUTION IS BY LONGEST MATCHING SPACE ID, which is the part callers
        get wrong. `LIKE '<space>\_%'` matches every table of a space whose id
        merely EXTENDS this one: with `prod_kg` and `prod_kg_test`, the
        first claims all of the second's tables and reports `test_rdf_quad` —
        an ordinary schema table — as unrecognised. A drop keyed off that is a
        step away from removing a live table of another space.
        """
        owner = owner_prefix = None
        for sid in space_ids:
            p = space_prefix(sid)
            if table_name.startswith(p + "_"):
                if owner is None or len(p) > len(owner_prefix):
                    owner, owner_prefix = sid, p
        if owner is None:
            return {"space_id": None, "suffix": None, "role": "foreign",
                    "reason": "no known space id is a prefix of this name"}

        suffix = table_name[len(owner_prefix) + 1:]
        # Partition children are `<table>_p<N>`; attribute them to the parent.
        base = suffix
        head, _, tail = suffix.rpartition("_p")
        if head and tail.isdigit():
            base = head

        if base in SparqlSQLSchema.get_table_names("X"):
            role, reason = "schema", ""
        elif base in SparqlSQLSchema._RETIRED_TABLE_SUFFIXES:
            role = "retired"
            reason = SparqlSQLSchema._RETIRED_TABLE_SUFFIXES[base]
        elif base.startswith(SparqlSQLSchema._DYNAMIC_TABLE_PREFIXES):
            role, reason = "dynamic_index", "one table per user-named index"
        else:
            role, reason = "unknown", "not created by this schema version"
        return {"space_id": owner, "suffix": base, "role": role,
                "reason": reason}

    @staticmethod
    def get_table_names(space_id: str) -> Dict[str, str]:
        """Return all per-space table names."""
        return {
            'term': f'{space_prefix(space_id)}_term',
            'rdf_quad': f'{space_prefix(space_id)}_rdf_quad',
            'datatype': f'{space_prefix(space_id)}_datatype',
            'rdf_pred_stats': f'{space_prefix(space_id)}_rdf_pred_stats',
            'rdf_stats': f'{space_prefix(space_id)}_rdf_stats',
            'rdf_value_stats': f'{space_prefix(space_id)}_rdf_value_stats',
            'edge': f'{space_prefix(space_id)}_edge',
            'edge_fanout': f'{space_prefix(space_id)}_edge_fanout',
            'entity_fanout': f'{space_prefix(space_id)}_entity_fanout',
            'frame_slot': f'{space_prefix(space_id)}_frame_slot',
            'entity_slot_sort': f'{space_prefix(space_id)}_entity_slot_sort',
            'entity_prop_sort': f'{space_prefix(space_id)}_entity_prop_sort',
            'frame_prop_sort': f'{space_prefix(space_id)}_frame_prop_sort',
            'vector_index': f'{space_prefix(space_id)}_vector_index',
            'geo': f'{space_prefix(space_id)}_geo',
            'geo_config': f'{space_prefix(space_id)}_geo_config',
            'fuzzy_mapping': f'{space_prefix(space_id)}_fuzzy_mapping',
            'fuzzy_mapping_property': f'{space_prefix(space_id)}_fuzzy_mapping_property',
            'fuzzy_band': f'{space_prefix(space_id)}_fuzzy_band',
            'fuzzy_phonetic_band': f'{space_prefix(space_id)}_fuzzy_phonetic_band',
            'search_mapping': f'{space_prefix(space_id)}_search_mapping',
            'search_mapping_index': f'{space_prefix(space_id)}_search_mapping_index',
            'search_mapping_property': f'{space_prefix(space_id)}_search_mapping_property',
            'fts_index': f'{space_prefix(space_id)}_fts_index',
            'segmentation_jobs': f'{space_prefix(space_id)}_segmentation_jobs',
            'document_segmentation_config': f'{space_prefix(space_id)}_document_segmentation_config',
            'index_sync_queue': f'{space_prefix(space_id)}_index_sync_queue',
        }

    # ------------------------------------------------------------------
    # Per-space DDL generators
    # ------------------------------------------------------------------

    @staticmethod
    def _partition_children(table_fqn: str, n: int) -> List[str]:
        """CREATE TABLE ... PARTITION OF statements for n HASH partitions."""
        base = table_fqn.split(".")[-1]
        return [
            f"CREATE TABLE IF NOT EXISTS {base}_p{i} PARTITION OF {table_fqn} "
            f"FOR VALUES WITH (MODULUS {n}, REMAINDER {i})"
            for i in range(n)
        ]

    def create_space_tables_sql(self, space_id: str,
                                partition_quads: int = 0) -> List[str]:
        """Return SQL statements to create all per-space tables.

        ``partition_quads`` > 0 builds a HASH(context_uuid)-partitioned rdf_quad
        with that many partitions, a slim 4-col PK, and a UUIDv7 quad_uuid
        default (requires PostgreSQL 18). 0 = the classic non-partitioned table.
        """
        t = self.get_table_names(space_id)
        stmts: List[str] = []

        # 1. Term dictionary
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['term']} (
                term_uuid    UUID PRIMARY KEY,
                term_text    TEXT NOT NULL,
                term_type    CHAR(1) NOT NULL CHECK (term_type IN ('U', 'L', 'B', 'G')),
                lang         VARCHAR(20),
                datatype_id  BIGINT,
                created_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                dataset      VARCHAR(50) NOT NULL DEFAULT 'primary',
                {numeric_term_column()},
                {datetime_term_column()},
                -- No URI over the limit (issues/283), for the writes that intern
                -- terms in SQL alone; the Python writers refuse it first.
                {uri_limit_constraint_sql(space_id)}
            )
        ''')

        # 2. Datatype lookup
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['datatype']} (
                datatype_id   BIGSERIAL PRIMARY KEY,
                datatype_uri  VARCHAR(255) NOT NULL UNIQUE,
                datatype_name VARCHAR(100),
                created_time  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 3. RDF quad table
        if partition_quads > 0:
            # Partitioned variant (P3): HASH(context_uuid) so graph-scoped
            # queries prune to one partition; slim 4-col PK (context_uuid is the
            # partition key, so it MUST be in the PK) which also gives true
            # (s,p,o,c) dedup; quad_uuid becomes a non-key UUIDv7 identity column
            # (PG18) for insert locality.
            stmts.append(f'''
                CREATE TABLE IF NOT EXISTS {t['rdf_quad']} (
                    subject_uuid   UUID NOT NULL,
                    predicate_uuid UUID NOT NULL,
                    object_uuid    UUID NOT NULL,
                    context_uuid   UUID NOT NULL,
                    quad_uuid      UUID NOT NULL DEFAULT uuidv7(),
                    dataset        VARCHAR(50) NOT NULL DEFAULT 'primary',
                    PRIMARY KEY (subject_uuid, predicate_uuid, object_uuid, context_uuid)
                ) PARTITION BY HASH (context_uuid)
            ''')
            stmts += self._partition_children(t['rdf_quad'], partition_quads)
        else:
            # Slim 4-col PK, matching the partitioned variant above. An RDF
            # graph is a SET of triples: SPARQL 1.1 Update says a triple "MAY be
            # considered to be processed with no action if that triple already
            # exists in the graph", so (s,p,o,c) is unique BY THE DATA MODEL and
            # the key should say so.
            #
            # It used to include quad_uuid, which defaults to a random UUID — so
            # an identical quad got a fresh key and never conflicted, and every
            # `ON CONFLICT DO NOTHING` on this table was a no-op. Verified by
            # re-inserting an existing quad: INSERT 0 1, row count 1 -> 2. Found
            # 1,323 duplicate quads across 6 spaces that way, one of them in a
            # 5.1M-quad space.
            #
            # quad_uuid stays as a non-key identity column, as in the
            # partitioned branch.
            stmts.append(f'''
                CREATE TABLE IF NOT EXISTS {t['rdf_quad']} (
                    subject_uuid   UUID NOT NULL,
                    predicate_uuid UUID NOT NULL,
                    object_uuid    UUID NOT NULL,
                    context_uuid   UUID NOT NULL,
                    quad_uuid      UUID NOT NULL DEFAULT gen_random_uuid(),
                    dataset        VARCHAR(50) NOT NULL DEFAULT 'primary',
                    PRIMARY KEY (subject_uuid, predicate_uuid, object_uuid, context_uuid)
                )
            ''')

        # 4. Predicate statistics (used by generator for join reordering)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['rdf_pred_stats']} (
                predicate_uuid UUID PRIMARY KEY,
                row_count      BIGINT NOT NULL DEFAULT 0,
                -- VESTIGIAL. Never written and never read since issues/142;
                -- kept only because dropping a column needs its own migration.
                --
                -- It existed to disambiguate ABSENCE from rdf_stats between
                -- "this pair has no quads" and "this pair was pruned", because
                -- the incremental sync resolved that the wrong way: it upserted
                -- `row_count = row_count + delta`, so a pruned pair reappeared
                -- holding ONLY its post-prune delta. Measured at 100,000 -> 1
                -- after a single write (issues/062), and it looked
                -- authoritative.
                --
                -- Both halves of that are gone. `prune_stats_tables` is
                -- deleted, and `recompute_stats_tables` has no delta
                -- arithmetic at all -- it rebuilds from the quads -- so absence
                -- now means exactly one thing and needs no flag to license it.
                pruned         BOOLEAN NOT NULL DEFAULT FALSE,
                -- DISTINCT OBJECTS of this predicate, so `row_count /
                -- object_count` is its mean subjects per object: what a probe
                -- BY OBJECT returns. PostgreSQL cannot see it (per-column
                -- statistics) and estimated a `hasKGGraphURI` probe at ~10
                -- rows where it returns ~1,000 (`issues/293`). NULL until the
                -- next `recompute_stats_tables`.
                object_count   BIGINT
            )
        ''')

        # 5. Predicate-object statistics
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['rdf_stats']} (
                predicate_uuid UUID NOT NULL,
                object_uuid    UUID NOT NULL,
                -- PER GRAPH, because every generated query is graph-scoped
                -- (`issues/163`). Counting a pair across the whole space
                -- reports a number no query will ever see, inflated by however
                -- many graphs share the pair, and these counts are the
                -- planner's inputs rather than a report: `choose_direction`
                -- compares two ends, and two ends inflated by DIFFERENT factors
                -- can invert the comparison and drive the walk from the larger.
                --
                -- Costs nothing where it buys nothing. Adding this to the
                -- recompute's GROUP BY leaves a single-graph space with exactly
                -- the same number of rows -- verified across all sixteen
                -- single-graph fixtures, identical on every one -- so the extra
                -- rows are paid only by spaces that genuinely span graphs.
                context_uuid   UUID NOT NULL,
                row_count      BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY (predicate_uuid, object_uuid, context_uuid)
            )
        ''')

        # 5b. Value quantiles, for RANGE selectivity on high-cardinality values.
        #
        # rdf_stats is a frequent-value list capped per predicate, so it answers
        # equality on a small value set exactly and a range over a large one not
        # at all. Measured coverage: score 100/100 distinct objects and category
        # 8/8, against occurred 196/68,502 and weight 2,000/64,525 — so
        # `occurred >= X` estimated 244 where the answer was 53,455.
        #
        # This is an EQUI-DEPTH histogram: bucket i holds the same number of
        # rows as every other, so only the boundaries need storing and the
        # selectivity of a range is (buckets above the value) / (buckets), with
        # interpolation inside the straddled bucket. Bounded by construction —
        # a few hundred rows per space, not one row per distinct value.
        stmts.append(f"""
            CREATE TABLE IF NOT EXISTS {t['rdf_value_stats']} (
                predicate_uuid UUID    NOT NULL,
                lane           TEXT    NOT NULL,
                bucket         INT     NOT NULL,
                lower_num      DOUBLE PRECISION,
                lower_dt       TIMESTAMP,
                total_rows     BIGINT  NOT NULL DEFAULT 0,
                -- The predicate's rdf_pred_stats count AS OF this build. The
                -- freshness reference, and deliberately NOT total_rows:
                -- total_rows counts quads with a value in THIS LANE, pred_stats
                -- counts every quad for the predicate, and the two diverge
                -- permanently on a mixed-type predicate — which would read as
                -- permanently stale. Comparing like with like means storing the
                -- pred_stats value here.
                --
                -- NULL means "built before this column existed": unknown, so no
                -- scaling and no staleness verdict, which is the behaviour
                -- before this existed.
                pred_rows      BIGINT,
                updated_time   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (predicate_uuid, lane, bucket)
            )
        """)

        # 6. Edge table (maintained by app-level sync; replaces edge MV).
        # Co-partitioned by HASH(context_uuid) with rdf_quad so edge-rewrite
        # joins are partition-wise; context_uuid is already in the PK.
        _part = " PARTITION BY HASH (context_uuid)" if partition_quads > 0 else ""
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['edge']} (
                edge_uuid        UUID NOT NULL,
                source_node_uuid UUID NOT NULL,
                dest_node_uuid   UUID NOT NULL,
                context_uuid     UUID NOT NULL,
                -- The edge node's vitaltype. Without it, telling
                -- Edge_hasKGSlot from Edge_hasEntityKGFrame needs a join back
                -- to rdf_quad on edge_uuid, which hands back the join
                -- reduction this table exists to provide. Measured on a
                -- three-hop traversal: 700ms untyped, 22s typed via quad
                -- joins (issues/060).
                --
                -- NULLABLE on purpose. An edge with hasEdgeSource and
                -- hasEdgeDestination but no vitaltype triple is still an edge,
                -- and populating this with an inner join would silently drop
                -- it — changing which rows the table describes rather than
                -- only how fast it answers.
                edge_type_uuid   UUID,
                PRIMARY KEY (edge_uuid, context_uuid)
            ){_part}''')
        if partition_quads > 0:
            stmts += self._partition_children(t['edge'], partition_quads)


        # 6b. Edge fan-out: how many rows one traversal step produces, per edge
        # kind and per direction.
        #
        # The metric no existing statistic expresses. rdf_stats and PostgreSQL's
        # stat_*_quad_po both describe single-table selectivity; the errors that
        # matter here are JOIN cardinality -- measured at 305x and 4,761x
        # underestimates on multi-hop traversals (issues/059). Fan-out is what
        # multiplies through those hops, and PostgreSQL cannot infer it from
        # column statistics.
        #
        # Keyed by relation type as well as edge type, because pooling loses the
        # answer. Measured on sp_kg_rel, all four Edge_hasKGRelation:
        #
        #     reportsTo  forward 1.00/1     backward 4.77/5      a tree
        #     worksFor   forward 1.00/1     backward 39.00/886   a hub
        #
        # Per edge type those average to something describing neither, and per
        # space (1.80/1.51) hides both.
        #
        # p99 and max are stored, not just avg, because the distribution is
        # skewed enough that a mean is unusable: wordnet's slot-value in-degree
        # averages 5.20 with a maximum of 1,342, so a plan chosen on the mean can
        # be 250x off.
        #
        # Bounded by (edge types x relation types x 2), so tens of rows.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['edge_fanout']} (
                edge_type_uuid     UUID NOT NULL,
                -- The all-zero uuid means "not a relation", because a NULL
                -- cannot participate in a primary key and a containment edge
                -- genuinely has no relation type. A sentinel keeps ON CONFLICT
                -- simple; the alternative is a unique index over COALESCE and
                -- an inference clause that has to match it exactly.
                relation_type_uuid UUID NOT NULL
                    DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
                direction          TEXT NOT NULL CHECK (direction IN ('forward','backward')),
                avg_fanout         DOUBLE PRECISION NOT NULL DEFAULT 0,
                p99_fanout         BIGINT NOT NULL DEFAULT 0,
                max_fanout         BIGINT NOT NULL DEFAULT 0,
                sample_nodes       BIGINT NOT NULL DEFAULT 0,
                updated_time       TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (edge_type_uuid, relation_type_uuid, direction)
            )''')

        # 8b. Entity fan-out — the HUB LIST.
        #
        # How wide a traversal gets from one entity, which `edge_fanout` cannot
        # say: that is keyed on (edge type, relation type, direction) and is an
        # aggregate over the whole space, built to choose a traversal DIRECTION.
        # Every traversal question that stays open comes back to "how wide does
        # the walk get from THIS entity" — see traversal_chain_plan.md GAP 7b.
        #
        # A LIST of hubs rather than a row per entity, because the distribution
        # is scale-free and only the tail costs anything: measured on
        # wordnet_frames, 80 entities of 109,734 have an out-degree >= 100
        # (0.073%) against a mean of 2.60 and a p99 of 20. Storing the top N
        # captures the whole cost profile in hundreds of rows instead of
        # millions, and an entity absent from the list is by construction not a
        # hub.
        #
        # Both directions, because a traversal can be pinned at either end.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['entity_fanout']} (
                entity_uuid   UUID NOT NULL,
                context_uuid  UUID NOT NULL,
                direction     TEXT NOT NULL,        -- 'forward' | 'backward'
                fanout        BIGINT NOT NULL,      -- DISTINCT neighbours, one hop
                updated_time  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (entity_uuid, context_uuid, direction)
            )''')

        # 7a. Frame-SLOT table — the general form of the frame collapse.
        #
        # `frame_entity` (below) hardcodes `urn:hasSourceEntity` and
        # `urn:hasDestinationEntity` in its COLUMN NAMES, and its builder filters
        # to those two. They are not schema: they are VALUES of `hasKGSlotType`,
        # as arbitrary as any other object, and a frame schema may use different
        # ones or have more than two slots. `issues/183` records the
        # consequence — such frames get no collapse and no warning.
        #
        # This table holds the role as DATA, one row per (frame, slot):
        # any role value, any arity. A query pattern collapses to one join per
        # slot arm with `role_uuid` = whatever constant that arm used.
        #
        # `entity_uuid` is nullable: a slot with a role but no
        # `hasEntitySlotValue` is still a slot of that frame, and an inner join
        # here would silently change which rows the table describes rather than
        # only how fast it answers — the same reasoning as the nullable columns
        # in `frame_entity` and `edge`.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['frame_slot']} (
                frame_uuid       UUID NOT NULL,
                slot_uuid        UUID NOT NULL,
                role_uuid        UUID NOT NULL,
                entity_uuid      UUID,
                context_uuid     UUID NOT NULL,
                frame_type_uuid  UUID,
                PRIMARY KEY (frame_uuid, slot_uuid, context_uuid)
            ){_part}''')

        # 7. `frame_entity` is NO LONGER CREATED. It named two
        # `hasKGSlotType` VALUES in its columns, so it could only ever
        # serve frames using those two roles — 26 of 29 local spaces use
        # others (`issues/183`). `frame_slot` above replaces it and holds
        # the role as data. Existing tables are dropped by
        # `scripts/migrate_drop_frame_entity.py`; the entry stays in
        # `drop_space_tables_sql` so tearing down an old space still
        # removes it.

        # `frame_slot` partitions on the same terms the other derived tables do.
        if partition_quads > 0:
            stmts += self._partition_children(t['frame_slot'], partition_quads)

        # 7b. Entity/slot sort table (issues/096). One row per slot reachable by
        # `entity -Edge_hasEntityKGFrame-> frame -Edge_hasKGSlot-> slot`,
        # carrying the slot's value and the three types the walk discriminates
        # on, so a sort by a slot value is an ordered index scan instead of a
        # six-way join: 360 ms -> 4.2 ms for a 25-row page on `prod_kg`, and
        # flat as the page deepens instead of O(offset).
        #
        # Keyed on the SLOT, not the entity: an entity may carry several slots
        # of the sort type (measured — 9,354 such pairs on prod_kg, up to 6),
        # and one row per slot is what lets a write delete precisely what it
        # invalidated rather than everything for the entity.
        #
        # The three type columns are NULLABLE for the reason
        # `frame_entity.frame_type_uuid` is: an untyped frame or entity is still
        # part of the walk, and an inner join would drop it from the table —
        # changing which rows it describes, not just how fast it answers.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['entity_slot_sort']} (
                slot_uuid         UUID NOT NULL,
                context_uuid      UUID NOT NULL,
                entity_uuid       UUID NOT NULL,
                frame_uuid        UUID NOT NULL,
                entity_type_uuid  UUID,
                -- The ORDERED frame types from the entity down to the slot's
                -- parent — a path, not one level, because a slot may sit under
                -- nested frames and a sort criterion names a type per level.
                -- A single column here excluded every child-frame slot, which
                -- on prod_kg was two of the eight columns the portal's lead
                -- list renders, absent with nothing to say so.
                frame_type_path   UUID[],
                slot_type_uuid    UUID,
                -- The value, in the same three lanes the term table splits on,
                -- so ordering is correct per type rather than lexical for all.
                -- Safe to denormalise: a term_uuid is a hash of its text, so a
                -- value's text cannot change under a row — only the QUAD
                -- linking slot to value can, and that is a write path this
                -- table is maintained by.
                value_text        TEXT,
                value_num         NUMERIC,
                value_dt          TIMESTAMP,
                -- What the text index orders and seeks on: `value_text` cut
                -- to a bounded prefix, because the whole value does not fit a
                -- btree entry and a long slot failed the write (issues/283,
                -- `sort_value_key`). `value_text` stays whole for projection.
                {value_key_column_sql()},
                PRIMARY KEY (slot_uuid, context_uuid)
            ){_part}''')
        if partition_quads > 0:
            stmts += self._partition_children(t['entity_slot_sort'], partition_quads)

        # The sibling of `entity_slot_sort` for DIRECT entity properties.
        #
        # `entity_slot_sort` makes a slot-valued sort O(page) by pre-walking the
        # entity -> frame -> slot -> value path. A sort or filter on a property
        # hanging straight off the entity has the same O(total) problem and none
        # of the hops, so it needs the same table with the walk removed.
        #
        # One row per (entity, context, property). A property may legitimately
        # carry SEVERAL values -- this is a general quad store -- and a sort needs
        # exactly one key per entity, so the row holds the MIN of them. That makes
        # DELETE a RECOMPUTE, not a row drop: removing the lexically first of three
        # values changes the key rather than clearing it. The write path must
        # re-derive from the surviving quads, never just delete.
        #
        # entity_type_uuid is NULLABLE for the reason it is in `entity_slot_sort`:
        # an untyped entity is still part of the population, and an inner join
        # would drop it from the table -- changing which rows it describes, not
        # just how fast it answers.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['entity_prop_sort']} (
                entity_uuid       UUID NOT NULL,
                context_uuid      UUID NOT NULL,
                entity_type_uuid  UUID,
                property_uuid     UUID NOT NULL,
                -- The value in the same three lanes the term table splits on, so
                -- ordering is correct per type rather than lexical for all. Safe
                -- to denormalise for the reason `entity_slot_sort` records: a
                -- term_uuid is a hash of its text, so a value's text cannot
                -- change under a row -- only the QUAD linking entity to value
                -- can, and that is a write path this table is maintained by.
                value_text        TEXT,
                value_num         NUMERIC,
                value_dt          TIMESTAMP,
                -- The bounded prefix the text indexes cover (issues/283).
                {value_key_column_sql()},
                -- EVERY value, where the lanes above hold only the MIN.
                --
                -- The two gates want different data from the same row. Sorting
                -- wants one key per entity, or an entity with three values is
                -- emitted three times. Filtering wants them all: every operator
                -- `uri_list` allows -- has / has_any / has_all / not_has /
                -- exists -- is a MEMBERSHIP test, and NONE is an ordering
                -- comparison, so the MIN cannot answer any of them.
                --
                -- Populated for every property, not just the `uri_list` one.
                -- This is a general quad store and any predicate may become
                -- multi-valued at any time; if `eq` were served from the MIN,
                -- it would match only the smallest value and silently return a
                -- subset -- the asymmetric failure `slot_sort_coverage` records,
                -- where a short answer still looks like a complete one.
                --
                -- TEXT[] uniformly, uris included, so one GIN index serves all
                -- of them. One element in the common case.
                --
                -- Each element is BOUNDED to the key length, like `value_key`:
                -- a GIN entry is capped at 2,712 bytes and a long value failed
                -- the write (issues/283). Membership stays exact for every
                -- literal shorter than the bound, and the readers decline the
                -- rest.
                value_all         TEXT[] NOT NULL DEFAULT '{{}}',
                -- The entity's URI, denormalised for the SAME reason the values
                -- are: `entity_uuid` is a hash of it, so it cannot change under
                -- the row.
                --
                -- It is here to be the TIE-BREAK, and that is a measured
                -- requirement rather than a convenience. The SPARQL query this
                -- table replaces breaks ties with `?s`, so the fast path must
                -- too or a tied page comes back in a different order. Two of the
                -- seven sortable properties are `uri` typed with a handful of
                -- distinct values, so sorting by one ties nearly every row and
                -- the tie-break IS the page order.
                --
                -- Breaking the tie by JOINING the term table instead cost
                -- exactly what this table exists to save: measured on a 74.5M
                -- quad space, a deep page went 2.1ms -> 123ms, and an all-tied
                -- sort 467ms. As the last index column it is an ordered scan
                -- again, and the page needs no term lookup at all.
                entity_uri        TEXT,
                PRIMARY KEY (entity_uuid, context_uuid, property_uuid)
            ){_part}''')
        if partition_quads > 0:
            stmts += self._partition_children(t['entity_prop_sort'], partition_quads)

        # `entity_prop_sort` for TOP-LEVEL (Assertion) FRAMES.
        #
        # Scoped to Assertions deliberately, because that is the tab the listing
        # sorts. `kgframes_endpoint` defines one as `hasKGFormType =
        # KGFormType_Assertion`, OR no `hasKGFormType` AND no
        # `hasFrameGraphURI` -- the unset default. The derivation below matches
        # that rule exactly rather than approximating it with "has no parent
        # edge": measured on the test stack the two DISAGREE (on `sp_lead_dup`,
        # 5,500 Assertions against 1,000 frames with no parent), and a
        # population that differs from what the tab lists is precisely the
        # plausible-subset failure this table must not have.
        #
        # `value_num` matters here where it does not for entities:
        # `hasFrameSequence` is an integer, so frames really do use all three
        # lanes.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['frame_prop_sort']} (
                frame_uuid        UUID NOT NULL,
                context_uuid      UUID NOT NULL,
                frame_type_uuid   UUID,
                property_uuid     UUID NOT NULL,
                value_text        TEXT,
                value_num         NUMERIC,
                value_dt          TIMESTAMP,
                -- Bounded, as in `entity_prop_sort` (issues/283).
                {value_key_column_sql()},
                value_all         TEXT[] NOT NULL DEFAULT '{{}}',
                -- The tie-break, for the reason the entity table records: the
                -- SPARQL query this replaces breaks ties with `?frame`, and
                -- `frame_uuid` is a hash of the URI, so tying on it reorders a
                -- tied page. Joining the term table for it instead cost the
                -- entity version 2.1ms -> 123ms on a deep page.
                frame_uri         TEXT,
                -- The RESOLVED form type: the explicit `hasKGFormType` where
                -- one is set, otherwise the endpoint's own default (no form
                -- type and no `hasFrameGraphURI` -> Assertion, with one ->
                -- Aspect).
                --
                -- A COLUMN, not a population filter, and that distinction is
                -- the point. An earlier revision indexed Assertions only, so
                -- Aspects were absent entirely, and the parent -> child hop
                -- over the EDGE table could only be answered for frames that
                -- happened to be Assertions. On `lead_nurture_grouped` every
                -- one of its 900,000 child frames resolves to Aspect, so none
                -- could be served. Traversal is general and must not care about
                -- form type; a tab is a filter, and a filter belongs in a
                -- column.
                form_type_uuid    UUID,
                PRIMARY KEY (frame_uuid, context_uuid, property_uuid)
            ){_part}''')
        if partition_quads > 0:
            stmts += self._partition_children(t['frame_prop_sort'], partition_quads)

        # 8. Vector index registry (per-space catalog of named vector indexes)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['vector_index']} (
                index_id        SERIAL PRIMARY KEY,
                index_name      VARCHAR(255) NOT NULL UNIQUE,
                dimensions      INT NOT NULL,
                distance_metric VARCHAR(20) NOT NULL DEFAULT 'cosine',
                provider        VARCHAR(50) NOT NULL DEFAULT 'vitalsigns_onnx',
                model_name      VARCHAR(255),
                provider_config JSONB,
                description     TEXT,
                created_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')


        # 10. Geo config (lightweight per-space config for geo population)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['geo_config']} (
                config_id       SERIAL PRIMARY KEY,
                enabled         BOOLEAN NOT NULL DEFAULT FALSE,
                auto_sync       BOOLEAN NOT NULL DEFAULT FALSE,
                geo_datatype_uris TEXT[] NOT NULL DEFAULT ARRAY[
                    'http://www.opengis.net/ont/geosparql#wktLiteral',
                    'http://vital.ai/ontology/vital-core#geoLocation'
                ],
                -- Recognition lists, matched against predicates already in the
                -- data. W3C Basic Geo (wgs84_pos) first: it is the standard
                -- vocabulary for point coordinates and what most third-party
                -- RDF uses. The namespace is http://, not https:// — the https
                -- URL serves the document, the http one appears in the data.
                -- Keep in step with DEFAULT_LAT_PREDICATES in geo_config_manager.
                lat_predicates  TEXT[] NOT NULL DEFAULT ARRAY[
                    'http://www.w3.org/2003/01/geo/wgs84_pos#lat',
                    'http://vital.ai/ontology/vital-aimp#hasLatitude'
                ],
                lon_predicates  TEXT[] NOT NULL DEFAULT ARRAY[
                    'http://www.w3.org/2003/01/geo/wgs84_pos#long',
                    'http://vital.ai/ontology/vital-aimp#hasLongitude'
                ],
                updated_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 11. Geo side-table (PostGIS geography for spatial queries)
        #     Uses serial PK to allow multiple rows per subject_uuid
        #     (entity with N geo slots → N entity-keyed rows + N slot-keyed rows)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['geo']} (
                geo_id          SERIAL PRIMARY KEY,
                subject_uuid    UUID NOT NULL,
                source_slot_uuid UUID,
                predicate_uuid  UUID,
                location        geography(Point, 4326) NOT NULL,
                latitude        DOUBLE PRECISION NOT NULL,
                longitude       DOUBLE PRECISION NOT NULL,
                context_uuid    UUID NOT NULL,
                updated_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (subject_uuid, source_slot_uuid, context_uuid)
            )
        ''')

        # 12. Fuzzy mapping (KG concept → fuzzy index association)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['fuzzy_mapping']} (
                mapping_id      SERIAL PRIMARY KEY,
                mapping_type    VARCHAR(50) NOT NULL,
                type_uri        VARCHAR(500),
                index_name      VARCHAR(255) NOT NULL,
                enabled         BOOLEAN NOT NULL DEFAULT TRUE,
                shingle_k       INTEGER NOT NULL DEFAULT 3,
                num_perm        INTEGER NOT NULL DEFAULT 64,
                lsh_threshold   FLOAT NOT NULL DEFAULT 0.3,
                phonetic_bonus  FLOAT NOT NULL DEFAULT 10.0,
                created_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 12b. Fuzzy mapping properties (child: predicate URIs per mapping)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['fuzzy_mapping_property']} (
                property_id     SERIAL PRIMARY KEY,
                mapping_id      INTEGER NOT NULL,
                property_uri    VARCHAR(500) NOT NULL,
                property_role   VARCHAR(20) NOT NULL DEFAULT 'include',
                ordinal         INTEGER DEFAULT 0,
                UNIQUE (mapping_id, property_uri),
                FOREIGN KEY (mapping_id) REFERENCES {t['fuzzy_mapping']}(mapping_id) ON DELETE CASCADE
            )
        ''')

        # 13. Shared search mapping (used by both FTS and vector indexes)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['search_mapping']} (
                mapping_id          SERIAL PRIMARY KEY,
                mapping_type        VARCHAR(50) NOT NULL,
                type_uri            VARCHAR(500),
                index_name          VARCHAR(255) NOT NULL,
                enabled             BOOLEAN NOT NULL DEFAULT TRUE,
                source_type         VARCHAR(20) NOT NULL DEFAULT 'default',
                separator           VARCHAR(20) DEFAULT '. ',
                include_pred_name   BOOLEAN DEFAULT FALSE,
                created_time        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 13b. Shared search mapping properties (child predicates)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['search_mapping_property']} (
                property_id     SERIAL PRIMARY KEY,
                mapping_id      INTEGER NOT NULL,
                property_uri    VARCHAR(500) NOT NULL,
                property_role   VARCHAR(20) NOT NULL DEFAULT 'include',
                ordinal         INTEGER DEFAULT 0,
                -- FTS weight A-D; NULL ranks as D (`fts_weights`).
                weight          CHAR(1) CHECK (weight IN ('A', 'B', 'C', 'D')),
                UNIQUE (mapping_id, property_uri),
                FOREIGN KEY (mapping_id) REFERENCES {t['search_mapping']}(mapping_id) ON DELETE CASCADE
            )
        ''')

        # 13c. Search mapping index junction table (links mappings to concrete indexes)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['search_mapping_index']} (
                id              SERIAL PRIMARY KEY,
                mapping_id      INTEGER NOT NULL,
                index_type      VARCHAR(10) NOT NULL CHECK (index_type IN ('vector', 'fts')),
                index_name      VARCHAR(255) NOT NULL,
                created_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (mapping_id, index_type, index_name),
                FOREIGN KEY (mapping_id) REFERENCES {t['search_mapping']}(mapping_id) ON DELETE CASCADE
            )
        ''')

        # 14. FTS index registry (per-space catalog of named FTS indexes)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['fts_index']} (
                index_id        SERIAL PRIMARY KEY,
                index_name      VARCHAR(255) NOT NULL UNIQUE,
                languages       VARCHAR(64)[] NOT NULL DEFAULT '{{english}}',
                -- ts_rank_cd normalization bitmask, per PostgreSQL docs.
                -- 0 = the PostgreSQL default, which IGNORES document length.
                -- On a short-text corpus that discards the main signal that
                -- separates documents: measured on 118,702 matching messages,
                -- norm=0 produced THREE distinct scores and norm=1 produced
                -- 101. Stored per index rather than hardcoded because it is an
                -- editorial choice — 1 divides by log(length) and so favours
                -- short documents, which on a mixed SMS/email corpus means
                -- ranking SMS above email at equal term density.
                rank_normalization INTEGER NOT NULL DEFAULT 0,
                created_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # 15. Fuzzy band table (MinHash LSH primary bands)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['fuzzy_band']} (
                band_id     INTEGER NOT NULL,
                band_hash   BYTEA NOT NULL,
                entity_key  VARCHAR(500) NOT NULL
            )
        ''')

        # 16. Fuzzy phonetic band table (MinHash LSH phonetic bands)
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['fuzzy_phonetic_band']} (
                band_id     INTEGER NOT NULL,
                band_hash   BYTEA NOT NULL,
                entity_key  VARCHAR(500) NOT NULL
            )
        ''')

        # 17. Document segmentation job queue.
        # 18. Document segmentation config.
        #
        # These two were created ON DEMAND by SegmentationJobManager and
        # SegmentationConfigManager at first use, so a space's schema depended on
        # which features had been exercised against it. That is the thing this
        # DDL is supposed to be the single answer to, and it cost twice: the
        # drop path had to grow a self-healing sweep because "on-demand tables
        # keep being added without anyone updating it", and one of the two was
        # missed there anyway and leaked an orphan table per space ever created
        # (116 on one local stack).
        #
        # Neither holds a denormalisation of rdf_quad and no query reads them,
        # so they are outside the derived-table contract
        # (planning_sql/derived_table_maintenance.md). They are here on the
        # simpler rule: every space gets the same schema at creation, and schema
        # is never a side effect of a data path.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['segmentation_jobs']} (
                job_id             SERIAL PRIMARY KEY,
                space_id           VARCHAR(200) NOT NULL,
                graph_id           TEXT NOT NULL,
                document_uri       TEXT NOT NULL,
                status             VARCHAR(20) NOT NULL DEFAULT 'pending',
                attempt_count      INTEGER NOT NULL DEFAULT 0,
                segment_count      INTEGER,
                segment_method_uri VARCHAR(500),
                max_segment_tokens INTEGER,
                error_message      TEXT,
                content_hash       VARCHAR(64),
                created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        ''')
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['document_segmentation_config']} (
                config_id          SERIAL PRIMARY KEY,
                document_type_uri  VARCHAR(500) NOT NULL,
                segment_method_uri VARCHAR(500) NOT NULL,
                max_segment_tokens INTEGER NOT NULL DEFAULT 512,
                min_segment_tokens INTEGER NOT NULL DEFAULT 50,
                overlap_tokens     INTEGER NOT NULL DEFAULT 0,
                enabled            BOOLEAN NOT NULL DEFAULT TRUE,
                auto_vectorize     BOOLEAN NOT NULL DEFAULT TRUE,
                created_time       TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (document_type_uri, segment_method_uri)
            )
        ''')

        # THE INDEX SYNC QUEUE (`issues/291`): subjects whose vector, geo,
        # fuzzy and FTS rows must be re-derived after a write. It replaces a
        # fire-and-forget task per write, which held an internal-pool
        # connection across the embedding call, had no bound on how many ran,
        # and was lost on a timeout or a restart.
        #
        # ONE ROW PER SUBJECT: a second write upserts the row, so a burst of
        # updates to one document is synced once. `generation` counts the
        # writes; a consumer deletes the row on completion only if it is the
        # generation it claimed, so a write that lands DURING a sync leaves the
        # row for another pass rather than being lost. `operation` is the
        # latest write's: a delete after an upsert is a delete.
        #
        # Shared by every app process: a claim is `FOR UPDATE SKIP LOCKED`
        # with a lease (`claimed_until`), so a consumer that dies mid-batch
        # gives its rows back when the lease runs out.
        stmts.append(f'''
            CREATE TABLE IF NOT EXISTS {t['index_sync_queue']} (
                context_uuid     UUID NOT NULL,
                subject_uuid     UUID NOT NULL,
                operation        TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
                generation       BIGINT NOT NULL DEFAULT 1,
                attempts         INTEGER NOT NULL DEFAULT 0,
                enqueued_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                next_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                claimed_by       TEXT,
                claimed_until    TIMESTAMPTZ,
                last_error       TEXT,
                PRIMARY KEY (context_uuid, subject_uuid)
            )
        ''')
        # ...and the trigger that fills it, in each write's own transaction
        # (`issues/291` step 2, `vectorization/index_sync_trigger.py`).
        from vitalgraph.vectorization.index_sync_trigger import create_sql as _isq_sql
        stmts += _isq_sql(space_id)

        assert_identifiers_fit(stmts, f"space_id={space_id!r}")

        return stmts

    def create_space_indexes_sql(self, space_id: str) -> List[str]:
        """Return SQL statements to create indexes on per-space tables.

        These are critical for the V2 pipeline which queries PostgreSQL
        directly (unlike the archived hybrid backend).
        """
        t = self.get_table_names(space_id)

        _idx = [
            # Term table indexes
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_term_tt ON {t['term']} USING hash (term_text)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_term_type ON {t['term']} (term_type)",
            # GIN trigram index for REGEX/CONTAINS/LIKE text filters (requires pg_trgm).
            # LITERAL TERMS ONLY (`issues/383`): URIs are ~98% of the term
            # text on a large space, and text search targets literal values.
            # Its pending-list limit keeps the GIN merge off the write path;
            # maintenance cleans the list (`trgm_pending`, plan P1.2 T1).
            trgm_index_definition_sql(space_id, t['term']),
            # Numeric range push-down support (issues/040 W2/W4). A plain
            # index on the generated column, NOT an expression index — see
            # numeric_term_column for why that distinction decides everything.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_term_num "
            f"ON {t['term']} ({NUMERIC_TERM_COLUMN})",
            # Same rationale as idx_*_term_num: without it the datetime
            # push-down's semi-join scans the term table by value.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_term_dt "
            f"ON {t['term']} ({DATETIME_TERM_COLUMN})",

            # Quad table indexes — essential for V2 SQL generation.
            #
            # NO single-column (predicate_uuid) or (context_uuid) index
            # (`issues/270`). `quad_po` / `quad_ps` lead with predicate_uuid and
            # `quad_ctx_pred` leads with context_uuid, so a B-tree on the
            # composite answers the same equality lookups. Every quad insert
            # maintains every index at a random page (UUID keys), and on
            # production's main KG space these two were the least used of nine
            # (26k and 385k scans, against hundreds of millions for the rest).
            # Verified on the vg test stack: with both dropped on every space,
            # the query-tier perf suite kept its buffer counts; the planner used
            # `quad_ps` where it had used `quad_pred`. Existing spaces drop them
            # with `scripts/migrate_drop_redundant_quad_indexes.py`.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_quad_subj ON {t['rdf_quad']} (subject_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_quad_obj ON {t['rdf_quad']} (object_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_quad_po ON {t['rdf_quad']} (predicate_uuid, object_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_quad_ps ON {t['rdf_quad']} (predicate_uuid, subject_uuid)",
            # No `quad_sp (subject_uuid, predicate_uuid)` (`issues/271`): it is
            # the leading prefix of the primary key (s, p, o, c), which serves
            # every lookup it did. 5.0 GB on production's main KG space, one
            # random-page write per quad. Verified on the vg test stack: with it
            # dropped on all 301 spaces the query-tier perf suite read no more
            # buffers anywhere (the planner took the pkey; seven traversal
            # benches re-arranged and read 7-15 % fewer).
            # Graph-scoped COVERING index (Tier 1 — billion_scale_strategy.md §5/§14).
            # Serves graph-scoped predicate scans (WHERE context=? AND predicate=?)
            # index-only — no heap. Measured ~3x fewer buffers vs the pre-existing
            # predicate index on 100K rows (Index-Only 984 vs Index Scan 2938),
            # and the page-count advantage grows cold/at scale (each page = a
            # potential random heap read into a ~120GB heap at 1B).
            #
            # NOTE: a (context_uuid, subject_uuid) covering index was evaluated and
            # dropped as redundant — the 5-column PK (subject, predicate, object,
            # context, quad_uuid) already serves subject-scoped-within-graph
            # lookups index-only (measured identical: 4 buffers, 0 heap fetches).
            # object_uuid is a KEY column, not INCLUDE payload. In INCLUDE it can
            # only ever be a filter, so a graph+predicate+object query — every
            # typed-entity listing, every slot-value filter — scanned the whole
            # (context, predicate) range and discarded almost all of it. Measured
            # on wordnet_frames (8.58M quads), 25-row page: 14,876 buffers /592ms
            # as a filter vs 5 buffers /0.21ms as an index condition, ~1,850x.
            #
            # Not a cardinality problem — the row estimate was already accurate
            # (111,113 est vs 109,745 actual), so extended statistics do not help
            # (tried). It is the LIMIT cost model assuming matching rows are
            # spread uniformly through the index range when they are clustered.
            #
            # Keeping subject_uuid in INCLUDE preserves the covering property:
            # the object-unbound graph-scoped scan is unchanged — Index Only
            # Scan, 0 heap fetches, identical buffers. Index size +0.24%.
            # See issues/039.
            #
            # It was briefly promoted to a trailing KEY column, to give the
            # paging LIMIT of issues/047 an ordered scan to stop on. Reverted:
            # it made wordnet multi-hop frame traversal ~2x slower —
            # frame_union 66ms -> 135ms, relationships 38ms -> 71ms — and the
            # 047 fence (SET LOCAL enable_sort = off) turns out not to need it,
            # holding at every page size on both anchors with this form. The
            # ordering it wanted is available from the primary key.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_quad_ctx_pred ON {t['rdf_quad']} (context_uuid, predicate_uuid, object_uuid) INCLUDE (subject_uuid)",

            # Stats: support the capped stats load (ORDER BY row_count LIMIT).
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_rdf_stats_rc ON {t['rdf_stats']} (row_count)",

            # Planner statistics (Tier 0 — high_cardinality_slot_value_query_plan.md).
            # predicate_uuid and object_uuid are strongly correlated for slot-value
            # triples (a value only ever appears as the object of one predicate), but
            # Postgres assumes independence and multiplies selectivities -> ~380x
            # UNDER-estimate of the driving rows -> it seeds an 8-way join at that leaf
            # and picks all nested loops -> 60s timeouts. Extended (mcv, ndistinct)
            # stats at a raised target teach it the correlation -> correct estimate ->
            # hash joins. Stats-only, non-destructive; takes effect on ANALYZE.
            quad_po_statistics_sql(space_id, t['rdf_quad']),
            # Per-column targets for the heavily-skewed UUID columns (mitigation §5).
            f"ALTER TABLE {t['rdf_quad']} "
            f"ALTER COLUMN predicate_uuid SET STATISTICS 1000, "
            f"ALTER COLUMN subject_uuid SET STATISTICS 1000, "
            f"ALTER COLUMN context_uuid SET STATISTICS 500, "
            f"ALTER COLUMN object_uuid SET STATISTICS 500",
            # num_val and dt_val are EXTREMELY sparse, and that breaks range
            # estimation at scale in a way that inverts with table size.
            #
            # Terms are deduplicated, so 100,000 entities sharing ~1,000 distinct
            # one-decimal ratings produce ~1,000 non-NULL num_val rows in a 10.4M
            # row term table — null_frac 0.99993. The default target samples
            # ~30,000 rows and therefore catches about TWO non-NULL values, which
            # is not a histogram. `num_val <= 65.0` then estimates rows=1 against
            # 809 actual, the planner drives a nested loop from that leaf, and a
            # 25-row page times out at 60s. The same index at 10k has 46 buckets,
            # estimates correctly, and makes the same query 4x FASTER — so the
            # index looked validated at the only scale where it works
            # (issues/056).
            #
            # A high target is cheap here precisely because the column is sparse:
            # ANALYZE on 10.4M rows took 8.3s and produced 356 buckets, which
            # turned two timeouts into 61ms and 229ms.
            f"ALTER TABLE {t['term']} "
            f"ALTER COLUMN {NUMERIC_TERM_COLUMN} SET STATISTICS 10000, "
            f"ALTER COLUMN {DATETIME_TERM_COLUMN} SET STATISTICS 10000",

            # Datatype lookup index
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_datatype_uri ON {t['datatype']} (datatype_uri)",

            # Edge table indexes
            # The endpoint indexes COVER the row: every column a hop reads
            # (`EDGE_ENDPOINT_INCLUDE`), so a walk is index-only. Without it each
            # hop fetched the heap row for its context and edge uuid, and a
            # three-hop walk up from 100,000 slots re-read ~400,000 heap pages
            # on every run (lead 100k `high_rated_edge_count`: 15-20 s steady,
            # 4.5 s covered). `scripts/migrate_edge_endpoint_covering.py`
            # rebuilds them on existing spaces.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_edge_src_dst ON {t['edge']} "
            f"(source_node_uuid, dest_node_uuid) INCLUDE {EDGE_ENDPOINT_INCLUDE}",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_edge_dst_src ON {t['edge']} "
            f"(dest_node_uuid, source_node_uuid) INCLUDE {EDGE_ENDPOINT_INCLUDE}",
            # NO single-column (edge_uuid) index (`issues/381`). The primary key
            # (edge_uuid, context_uuid) leads with it and serves every edge_uuid
            # lookup, join and ordered scan. It was copied from the edge
            # materialized view, which could not have a primary key, and cost one
            # more random index write per edge. Existing spaces drop it with
            # `scripts/migrate_drop_redundant_quad_indexes.py`.
            # Typed traversal in each direction. A hop is normally "these
            # destinations, of this edge type", so the type leads and the
            # endpoint follows; without these the type predicate is a filter
            # applied after the endpoint lookup rather than part of the seek.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_edge_type_dst "
            f"ON {t['edge']} (edge_type_uuid, dest_node_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_edge_type_src "
            f"ON {t['edge']} (edge_type_uuid, source_node_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_edge_ctx ON {t['edge']} (context_uuid)",

            # Frame-entity table indexes
            # frame_slot: driven from either end, and from the role.
            # COVERING, and it is not optional. The collapse joins on
            # (context, role, frame) and reads slot_uuid + entity_uuid; without
            # the INCLUDE the reference CONSTRUCT measured 2,032,883 buffers
            # against `frame_entity`'s 903,218, and with it 902,869 — parity.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_cover ON {t['frame_slot']} (context_uuid, role_uuid, frame_uuid) INCLUDE (slot_uuid, entity_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_role_entity ON {t['frame_slot']} (role_uuid, entity_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_entity_role ON {t['frame_slot']} (entity_uuid, role_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_frame_role ON {t['frame_slot']} (frame_uuid, role_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_slot ON {t['frame_slot']} (slot_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fs_ctx ON {t['frame_slot']} (context_uuid)",
            # Type-leading, mirroring idx_*_edge_type_src/_dst. A typed
            # traversal filters on the type and then walks by source or dest,
            # so the type has to lead for the scan to start there.

            # Entity/slot sort indexes (issues/096). Each is the FULL sort key
            # for one value lane, ending in entity_uuid so the scan is
            # index-only — the measured page did no heap access at all, which is
            # where 423,742 buffers became 58.
            #
            # Three lanes rather than one because SPARQL orders by TYPE, not
            # lexically: a datetime slot sorted as text puts "9" after "10".
            # `term` splits the same way for the same reason.
            #
            # COLLATE "C" matches what the generator emits for a text ORDER BY;
            # under any other collation the index cannot serve the sort and the
            # planner silently falls back to the six-way join this replaces.
            #
            # On `value_key`, NOT `value_text` -- here and in every text index
            # on the two prop-sort tables below. A btree entry is capped at
            # 2,704 bytes and `value_text` is unbounded, so one long slot value
            # failed the write that carried it (issues/283).
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_text "
            f"ON {t['entity_slot_sort']} (context_uuid, entity_type_uuid, "
            f"frame_type_path, slot_type_uuid, {VALUE_KEY_COLUMN} COLLATE \"C\", entity_uuid)",
            # PARTIAL, and that is load-bearing twice over. Every row has a
            # value_text (a term always has text) but only numeric and temporal
            # literals have num_val / dt_val, so unrestricted these two would
            # index mostly NULLs.
            #
            # More importantly they would COMPETE. Measured on prod_kg with
            # all three unrestricted, the planner served a TEXT sort from the
            # datetime index — same leading four columns, cheaper to scan, and
            # missing `value_text`, so the index-only scan became an Index Scan
            # with heap fetches: 58 buffers became 2,918 and 4 ms became 15 ms.
            # A partial index cannot be chosen unless the query implies its
            # predicate, which is what keeps a text sort on the text index.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_num "
            f"ON {t['entity_slot_sort']} (context_uuid, entity_type_uuid, "
            f"frame_type_path, slot_type_uuid, value_num, entity_uuid) "
            f"WHERE value_num IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_dt "
            f"ON {t['entity_slot_sort']} (context_uuid, entity_type_uuid, "
            f"frame_type_path, slot_type_uuid, value_dt, entity_uuid) "
            f"WHERE value_dt IS NOT NULL",
            # Incremental maintenance walks up from a touched entity or frame;
            # without these the per-write DELETE is a seq scan of the table.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_entity "
            f"ON {t['entity_slot_sort']} (entity_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_frame "
            f"ON {t['entity_slot_sort']} (frame_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_ess_ctx "
            f"ON {t['entity_slot_sort']} (context_uuid)",
            # `entity_prop_sort`, mirroring the `ess` indexes above -- including
            # the two details that cost measurement to learn there and would cost
            # it again here. COLLATE "C" must match what the generator emits for a
            # text ORDER BY or the index cannot serve the sort and the planner
            # SILENTLY falls back to the scan this replaces. And the num/dt
            # indexes are PARTIAL so they cannot compete with the text index for a
            # text sort: unrestricted, they share its leading columns, are cheaper
            # to scan, and lack `value_text`, which turned an index-only scan into
            # an Index Scan with heap fetches (58 buffers -> 2,918, 4ms -> 15ms).
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_text "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, "
            f"property_uuid, {VALUE_KEY_COLUMN} COLLATE \"C\", entity_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_num "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, "
            f"property_uuid, value_num, entity_uri) WHERE value_num IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_dt "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, "
            f"property_uuid, value_dt, entity_uri) WHERE value_dt IS NOT NULL",
            # THE SAME TWO SORTS WITHOUT THE TYPE COLUMN, because a listing may
            # sort the whole space ("all entities by name") and then
            # `entity_type_uuid` is unconstrained. The indexes above lead with
            # it, so an untyped sort cannot use them for ordering at all:
            # measured on a 74.5M-quad space, the first page fell to a parallel
            # Gather Merge over 13,977 buffers at 125 ms, against 0.4 ms for the
            # same sort with a type bound.
            #
            # Only text and timestamp, because those are the only lanes a sort
            # reads -- of the seven sortable properties, five are `string`/`uri`
            # (which order as text) and two are `dateTime`. None is numeric, so
            # `value_num` has no untyped twin.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_any_text "
            f"ON {t['entity_prop_sort']} (context_uuid, property_uuid, "
            f"{VALUE_KEY_COLUMN} COLLATE \"C\", entity_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_any_dt "
            f"ON {t['entity_prop_sort']} (context_uuid, property_uuid, "
            f"value_dt, entity_uri) WHERE value_dt IS NOT NULL",
            # DESCENDING SORTS NEED THEIR OWN INDEXES, because the ordering
            # is MIXED: the value descends but the URI tie-break ascends, to
            # match the `ORDER BY DESC(?sort_val) ?s` this replaces. A btree
            # scanned backwards reverses EVERY column, giving `entity_uri DESC`
            # — so neither direction of the ascending index above can serve it,
            # and PostgreSQL sorts instead. Measured: 49 ms and 15,041 buffers
            # against 0.46 ms and 28 for the same query ascending.
            #
            # TYPED ONLY, deliberately. Every listing that sorts descending in
            # practice also names a type (the portal always sends one), and each
            # extra index is paid on every write by the per-quad sync. An
            # UNTYPED descending sort still falls back to a sort; add the
            # `_any_` variants if one ever appears in a real workload.
            # NULLS LAST is explicit and load-bearing: a DESC btree defaults
            # to NULLS FIRST, and the ORDER BY says `DESC NULLS LAST`, so
            # without it the index is built and then never chosen. It was, and
            # the query still sorted at 56 ms while an unused index sat beside
            # it. The ordering spec has to match exactly, NULL placement
            # included -- even for the partial index, which can hold no NULLs.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_text_desc "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, "
            f"property_uuid, {VALUE_KEY_COLUMN} COLLATE \"C\" DESC NULLS LAST, entity_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_dt_desc "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, "
            f"property_uuid, value_dt DESC NULLS LAST, entity_uri) "
            f"WHERE value_dt IS NOT NULL",
            # A TYPED LISTING WITH NO SORT: "all NurtureActions, default
            # order", which is the most common browse there is. Without this it
            # is the one shape the table declines, and it falls to the SPARQL
            # walk measured at 3.7 s warm.
            #
            # `entity_uri` directly after the type, with no property or value
            # between them, so `SELECT DISTINCT entity_uri ... ORDER BY
            # entity_uri` is an ordered index-only scan: the duplicates (one row
            # per indexed property) are ADJACENT, so dedup is a unique-scan
            # rather than a hash. The `_eps_text` family cannot serve it —
            # `value_text` sits ahead of `entity_uri` there, so the same query
            # would sort the type's whole population.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_type_uri "
            f"ON {t['entity_prop_sort']} (context_uuid, entity_type_uuid, entity_uri)",
            # Membership for the filter gate: `value_all @> ARRAY[x]`. GIN
            # because the operators are containment, not ordering -- a btree on
            # the MIN lanes cannot answer them at all.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_all "
            f"ON {t['entity_prop_sort']} USING GIN (value_all)",
            # Incremental maintenance re-derives every property of one touched
            # entity; without this that per-write DELETE is a seq scan.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_eps_entity "
            f"ON {t['entity_prop_sort']} (entity_uuid)",
            # `frame_prop_sort`, the same five shapes plus the untyped pair.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_text "
            f"ON {t['frame_prop_sort']} (context_uuid, frame_type_uuid, "
            f"property_uuid, {VALUE_KEY_COLUMN} COLLATE \"C\", frame_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_num "
            f"ON {t['frame_prop_sort']} (context_uuid, frame_type_uuid, "
            f"property_uuid, value_num, frame_uri) WHERE value_num IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_dt "
            f"ON {t['frame_prop_sort']} (context_uuid, frame_type_uuid, "
            f"property_uuid, value_dt, frame_uri) WHERE value_dt IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_any_text "
            f"ON {t['frame_prop_sort']} (context_uuid, property_uuid, "
            f"{VALUE_KEY_COLUMN} COLLATE \"C\", frame_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_any_num "
            f"ON {t['frame_prop_sort']} (context_uuid, property_uuid, "
            f"value_num, frame_uri) WHERE value_num IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_any_dt "
            f"ON {t['frame_prop_sort']} (context_uuid, property_uuid, "
            f"value_dt, frame_uri) WHERE value_dt IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_all "
            f"ON {t['frame_prop_sort']} USING GIN (value_all)",
            # Form-type-scoped ordering: what the Assertion and Aspect tabs
            # sort by. The `_any_` pair above serves the All tab, and the
            # parent-scoped hop needs neither — it arrives as an INTERSECT on
            # frame_uuid from the edge table.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_form_text "
            f"ON {t['frame_prop_sort']} (context_uuid, form_type_uuid, "
            f"property_uuid, {VALUE_KEY_COLUMN} COLLATE \"C\", frame_uri)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_form_num "
            f"ON {t['frame_prop_sort']} (context_uuid, form_type_uuid, "
            f"property_uuid, value_num, frame_uri) WHERE value_num IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fps_frame "
            f"ON {t['frame_prop_sort']} (frame_uuid)",
            # Document segmentation job queue and config. These indexes lived in
            # SegmentationJobManager / SegmentationConfigManager and were created
            # on demand with their tables, so a space had them only if the
            # feature had run against it. Schema comes from one place now.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_sj_status "
            f"ON {t['segmentation_jobs']} (status, created_at) "
            f"WHERE status IN ('pending', 'failed', 'vectorizing')",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_sj_doc "
            f"ON {t['segmentation_jobs']} (document_uri, created_at DESC)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_sj_space "
            f"ON {t['segmentation_jobs']} (space_id, status)",
            # ONE ACTIVE JOB PER DOCUMENT (`issues/174` item 3).
            #
            # `enqueue` cancels any pending/in_progress job for a document and
            # then inserts, as two statements with nothing holding them
            # together. Under READ COMMITTED a second enqueue does not see the
            # first one's uncommitted INSERT, so its cancel matches nothing and
            # both rows land — two active jobs for one document, which
            # `claim_next` will hand to two workers. Its
            # `FOR UPDATE SKIP LOCKED` stops two workers taking the SAME job; it
            # cannot stop them taking two jobs that should never both exist.
            #
            # A partial unique index is the right shape here, unlike the one
            # withdrawn in issues/175: this is a job queue the KG layer owns
            # entirely, not a general quad store, so the invariant is ours to
            # declare and cannot be contradicted by legitimately different data.
            # SHORT SUFFIX DELIBERATELY. PostgreSQL truncates identifiers at 63
            # bytes, and the descriptive name this started with
            # (`_one_active_per_document_idx`) overflowed for longer space ids —
            # 66 bytes for a test space — so the index existed under a truncated
            # name and the schema-completeness check could not find it. It fit
            # for production's shorter ids, which is exactly why only the test
            # caught it.
            f"CREATE UNIQUE INDEX IF NOT EXISTS "
            f"idx_{space_prefix(space_id)}_sj_active_uq "
            f"ON {t['segmentation_jobs']} (document_uri) "
            f"WHERE status IN ('pending', 'in_progress')",
            f"CREATE INDEX IF NOT EXISTS "
            f"idx_{space_prefix(space_id)}_dsc_doctype "
            f"ON {t['document_segmentation_config']} (document_type_uri) "
            f"WHERE enabled = TRUE",
            # The claim's order: the next row due (`issues/291`).
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_isq_due "
            f"ON {t['index_sync_queue']} (next_attempt_at)",

            # Geo table indexes
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_geo_gist ON {t['geo']} USING gist (location)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_geo_subj ON {t['geo']} (subject_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_geo_slot ON {t['geo']} (source_slot_uuid)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_geo_ctx ON {t['geo']} (context_uuid)",

            # Fuzzy band table indexes
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fuzzy_band_lookup ON {t['fuzzy_band']} (band_id, band_hash)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fuzzy_band_entity ON {t['fuzzy_band']} (entity_key)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fuzzy_pband_lookup ON {t['fuzzy_phonetic_band']} (band_id, band_hash)",
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fuzzy_pband_entity ON {t['fuzzy_phonetic_band']} (entity_key)",

            # "who are the hubs, widest first" — the only query this table has.
            f"CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_entity_fanout_top ON {t['entity_fanout']} (direction, fanout DESC)",

            # One search / fuzzy mapping per (index, mapping type, type URI).
            *mapping_key_index_sql(space_id),
        ]
        # Refuse the statements that do not fit, not the whole space. One
        # over-long name used to deny every index here (`issues/196`).
        _idx, _rejected = split_by_identifier_fit(_idx, f"space_id={space_id!r}")
        if _rejected:
            logger.error(
                "space_id=%r: %d index(es) NOT created — their names exceed "
                "PostgreSQL's %d-byte limit and would be silently truncated: "
                "%s. The space id is %d bytes; the longest this schema supports "
                "is %d. Every other index for this space WAS created; rename the "
                "space to recover these.",
                space_id, len(_rejected), PG_MAX_IDENTIFIER_BYTES,
                sorted({n for _s, names in _rejected for n in names})[:3],
                len(space_id.encode("utf-8")), max_space_id_bytes())
        return _idx

    def drop_space_tables_sql(self, space_id: str) -> List[str]:
        """Return SQL statements to drop all per-space tables/views."""
        t = self.get_table_names(space_id)
        return [
            f"DROP TABLE IF EXISTS {t['frame_slot']} CASCADE",
            # RETIRED tables are not in `get_table_names` — that map is what
            # `test_new_space_matches_schema` treats as "must exist" — but a
            # space made before the change still has them, so they are dropped
            # from the single list that defines what "retired" means.
            *SparqlSQLSchema.retired_table_sql(space_id),
            f"DROP TABLE IF EXISTS {t['entity_slot_sort']} CASCADE",
            f"DROP TABLE IF EXISTS {t['entity_prop_sort']} CASCADE",
            f"DROP TABLE IF EXISTS {t['frame_prop_sort']} CASCADE",
            f"DROP TABLE IF EXISTS {t['edge']} CASCADE",
            f"DROP TABLE IF EXISTS {t['rdf_stats']} CASCADE",
            f"DROP TABLE IF EXISTS {t['rdf_pred_stats']} CASCADE",
            # Added later than the rest and missed here, so every drop_space
            # logged them as orphans and relied on the fallback sweep.
            f"DROP TABLE IF EXISTS {t['rdf_value_stats']} CASCADE",
            f"DROP TABLE IF EXISTS {t['edge_fanout']} CASCADE",
            f"DROP TABLE IF EXISTS {t['entity_fanout']} CASCADE",
            f"DROP TABLE IF EXISTS {t['rdf_quad']} CASCADE",
            f"DROP TABLE IF EXISTS {t['term']} CASCADE",
            f"DROP TABLE IF EXISTS {t['datatype']} CASCADE",
            f"DROP TABLE IF EXISTS {t['geo']} CASCADE",
            f"DROP TABLE IF EXISTS {t['geo_config']} CASCADE",
            f"DROP TABLE IF EXISTS {t['vector_index']} CASCADE",
            f"DROP TABLE IF EXISTS {t['fuzzy_phonetic_band']} CASCADE",
            f"DROP TABLE IF EXISTS {t['fuzzy_band']} CASCADE",
            f"DROP TABLE IF EXISTS {t['fuzzy_mapping_property']} CASCADE",
            f"DROP TABLE IF EXISTS {t['fuzzy_mapping']} CASCADE",
            f"DROP TABLE IF EXISTS {t['fts_index']} CASCADE",
            f"DROP TABLE IF EXISTS {t['search_mapping_index']} CASCADE",
            f"DROP TABLE IF EXISTS {t['search_mapping_property']} CASCADE",
            f"DROP TABLE IF EXISTS {t['search_mapping']} CASCADE",
            f"DROP TABLE IF EXISTS {t['index_sync_queue']} CASCADE",
            f"DROP FUNCTION IF EXISTS {space_prefix(space_id)}_isq_capture() CASCADE",
            # the write log (`write_log`), where a script installed it
            f"DROP TABLE IF EXISTS {space_prefix(space_id)}_write_log CASCADE",
            f"DROP FUNCTION IF EXISTS {space_prefix(space_id)}_wlog_capture() CASCADE",
        ]

    def drop_space_indexes_sql(self, space_id: str) -> List[str]:
        """Return SQL to drop per-space indexes (for bulk load optimization)."""
        t = self.get_table_names(space_id)
        return [
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_term_tt",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_term_type",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_term_trgm",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_term_num",
            # Kept although the schema no longer builds quad_pred / quad_ctx
            # (`issues/270`) or quad_sp (`issues/271`): a bulk load on an older
            # space then removes them and rebuilds only what the schema lists.
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_pred",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_subj",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_obj",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_ctx",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_po",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_ps",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_quad_sp",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_datatype_uri",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_fuzzy_band_lookup",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_fuzzy_band_entity",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_fuzzy_pband_lookup",
            f"DROP INDEX IF EXISTS idx_{space_prefix(space_id)}_fuzzy_pband_entity",
        ]

    # ------------------------------------------------------------------
    # Async helpers (execute against a connection)
    # ------------------------------------------------------------------

    @staticmethod
    async def create_space(conn, space_id: str, partition_quads: int = 0,
                           strict: bool = True) -> None:
        """Create all per-space tables, indexes, and seed datatypes.

        ``partition_quads`` > 0 creates a HASH(context_uuid)-partitioned rdf_quad
        (slim 4-col PK + UUIDv7, PG18) — see create_space_tables_sql.

        Space creation is all-or-nothing: with ``strict`` (the default) a failure
        in any step — including the vector/FTS bootstraps — propagates, so a
        caller running this inside a transaction gets a complete space or none
        at all. Pass ``strict=False`` only to tolerate bootstrap failures and
        leave a space without its vector/FTS infrastructure.

        REFUSES A SPACE ID THAT CANNOT CARRY THIS SCHEMA'S NAMES. Checked HERE,
        at creation, because that is where a rename is free. The generators
        cannot do it — `max_space_id_bytes` derives the limit BY calling them,
        so a check inside one recurses — and the names that overflow first are
        INDEX names, so the table DDL never sees the problem at all.

        Without this, an over-long id created a space that looked fine and was
        missing indexes, discovered months later at whatever migration first
        generated them. `space_lead_dataset_test` reached that state and cannot
        be repaired without a rename (`issues/196`).
        """
        _limit = max_space_id_bytes()
        if len(space_id.encode("utf-8")) > _limit:
            raise ValueError(
                f"space_id={space_id!r} is {len(space_id.encode('utf-8'))} "
                f"bytes; the longest this schema supports is {_limit}. Index "
                f"names derived from it would exceed PostgreSQL's "
                f"{PG_MAX_IDENTIFIER_BYTES}-byte limit and be SILENTLY "
                f"TRUNCATED. Shorten the space id — renaming is free now and "
                f"is not once data is loaded.")
        await SparqlSQLSchema.create_space_core(conn, space_id, partition_quads)
        await SparqlSQLSchema.bootstrap_space_extras(conn, space_id, strict=strict)
        logger.info("Created space tables for: %s", space_id)

    @staticmethod
    async def create_space_core(conn, space_id: str, partition_quads: int = 0) -> None:
        """Create per-space tables, indexes and seed datatypes.

        Contains only the critical DDL, so it is safe to run inside an explicit
        transaction — every statement here raises on failure rather than being
        swallowed.
        """
        schema = SparqlSQLSchema()

        for stmt in schema.create_space_tables_sql(space_id, partition_quads):
            await conn.execute(stmt)

        for stmt in schema.create_space_indexes_sql(space_id):
            await conn.execute(stmt)

        # Seed standard datatypes
        t = schema.get_table_names(space_id)
        await conn.executemany(
            f"INSERT INTO {t['datatype']} (datatype_uri, datatype_name) "
            f"VALUES ($1, $2) ON CONFLICT (datatype_uri) DO NOTHING",
            STANDARD_DATATYPES,
        )

    @staticmethod
    async def bootstrap_space_extras(conn, space_id: str,
                                     strict: bool = True) -> None:
        """Bootstrap the per-space vector/FTS infrastructure.

        With ``strict`` (the default) any failure propagates, so a caller
        running this inside a transaction gets all-or-nothing space creation.
        ``strict=False`` restores the older tolerant behaviour, which logs and
        continues — only safe outside a transaction, since a swallowed error
        would otherwise leave the enclosing transaction in an aborted state.
        """
        # Bootstrap document_segments vector index + mapping
        try:
            from vitalgraph.document.vector_index_setup import (
                setup_document_segments_vectorization,
            )
            ok = await setup_document_segments_vectorization(conn, space_id)
            if ok:
                logger.info("Bootstrapped document_segments vector index for: %s", space_id)
            elif strict:
                raise RuntimeError(
                    f"document_segments vector bootstrap returned failure for {space_id}"
                )
            else:
                logger.warning("Could not bootstrap document_segments index for: %s", space_id)
        except Exception as ve:
            if strict:
                raise
            logger.warning(
                "document_segments vector bootstrap failed (non-critical): %s", ve
            )

        # NOTE: kgtype_default search infra is NOT bootstrapped per-space.
        # KG Types live in the centralized sp_kg_types system space only.

        # Bootstrap FTS indexes for any registered vector indexes
        try:
            from vitalgraph.vectorization.fts_index_lifecycle import ensure_fts_index
            vi_table = f"{space_prefix(space_id)}_vector_index"
            rows = await conn.fetch(
                f"SELECT index_name FROM {vi_table}"
            )
            for row in rows:
                await ensure_fts_index(conn, space_id, row['index_name'])
        except Exception as fe:
            if strict:
                raise
            logger.warning(
                "FTS index bootstrap failed (non-critical): %s", fe
            )

    @staticmethod
    async def drop_space(conn, space_id: str) -> None:
        """Drop all per-space tables and views.

        In addition to the well-known tables, dynamically discovers and drops
        any ``_vec_*`` and ``_fts_*`` data tables that were created by
        vector/FTS index lifecycle operations.
        """
        # First drop dynamically-named data tables (_vec_*, _fts_*)
        # so foreign-key references don't block registry table drops.
        dynamic_rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' "
            "  AND (table_name LIKE $1 OR table_name LIKE $2)",
            f"{space_prefix(space_id)}_vec_%",
            f"{space_prefix(space_id)}_fts_%",
        )
        for row in dynamic_rows:
            tbl = row["table_name"]
            # Skip the registry table (handled by drop_space_tables_sql)
            if tbl == f"{space_prefix(space_id)}_fts_index":
                continue
            await conn.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
            logger.debug("Dropped dynamic table: %s", tbl)

        # segmentation_jobs is created on demand by SegmentationJobManager
        # (not by create_space_tables_sql), so it is not in the static drop
        # list and would otherwise be left behind on every drop.
        await conn.execute(
            f"DROP TABLE IF EXISTS {space_prefix(space_id)}_segmentation_jobs CASCADE"
        )

        # Same for document_segmentation_config, created on demand by
        # SegmentationConfigManager (segmentation_config_manager.py:85). It was
        # missed here, so every space ever created left one behind: a local test
        # stack had 116 orphans (7.4 MB) belonging to spaces long deleted.
        await conn.execute(
            f"DROP TABLE IF EXISTS {space_prefix(space_id)}_document_segmentation_config CASCADE"
        )

        # Also drop any trigger functions left by FTS data tables
        fn_rows = await conn.fetch(
            "SELECT routine_name FROM information_schema.routines "
            "WHERE routine_schema = 'public' "
            "  AND routine_name LIKE $1",
            f"{space_prefix(space_id)}_fts_%_tsv_trigger",
        )
        for row in fn_rows:
            await conn.execute(f"DROP FUNCTION IF EXISTS {row['routine_name']}() CASCADE")

        # Every RETIRED table, from the one list that defines them. Naming
        # them here as well is how `frame_entity` came to be dropped in one
        # path and kept in another.
        for stmt in SparqlSQLSchema.retired_table_sql(space_id):
            await conn.execute(stmt)

        # Drop well-known tables
        schema = SparqlSQLSchema()
        for stmt in schema.drop_space_tables_sql(space_id):
            await conn.execute(stmt)

        # Final sweep: anything still named for this space.
        #
        # Everything above is a hand-maintained list, and on-demand tables keep
        # being added without anyone updating it — segmentation_jobs was caught
        # once, document_segmentation_config was missed and leaked one table per
        # space ever created (116 orphans on one local stack). This makes the
        # drop self-healing: a new on-demand table is removed automatically, and
        # the warning names it so the explicit list can be updated.
        all_tables = [
            r["table_name"] for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
        ]
        other_space_ids = [
            r["space_id"] for r in await conn.fetch("SELECT space_id FROM space")
            if r["space_id"] != space_id
        ]
        leftovers = SparqlSQLSchema.orphan_tables_for_space(
            all_tables, space_id, other_space_ids,
        )
        if leftovers:
            logger.warning(
                "drop_space(%s): %d table(s) not in the explicit drop list — "
                "dropping and worth adding there: %s",
                space_id, len(leftovers), ", ".join(sorted(leftovers)),
            )
            for tbl in leftovers:
                await conn.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')

        logger.info("Dropped space tables for: %s", space_id)

    @staticmethod
    def orphan_tables_for_space(
        all_tables: List[str], space_id: str, other_space_ids: List[str],
        prefix: Optional[str] = None,
    ) -> List[str]:
        """
        Tables named for ``space_id`` that survived the explicit drops.

        Prefix matching is done in Python rather than SQL ``LIKE`` on purpose:
        ``_`` is a LIKE wildcard, so ``LIKE 'my_space_%'`` also matches
        ``myXspace_...``. More importantly, one space id can be a prefix of
        another — dropping ``e2e_test`` must never take ``e2e_test_extra``'s
        tables with it — so any table belonging to a longer space id is excluded.

        `prefix` overrides `space_prefix(space_id)`, for the re-key, which has to
        find a space's objects under a prefix that is not yet (or no longer) the
        one `space_prefix` gives.
        """
        prefix = f"{prefix or space_prefix(space_id)}_"
        # Other spaces' prefixes that would themselves match ours, longest first.
        shadowing = sorted(
            (p for p in map(space_prefix, other_space_ids) if p.startswith(prefix)),
            key=len, reverse=True,
        )
        out = []
        for tbl in all_tables:
            if not tbl.startswith(prefix):
                continue
            if any(tbl.startswith(f"{p}_") or tbl == p for p in shadowing):
                continue  # belongs to a different, longer-named space
            out.append(tbl)
        return out

    @staticmethod
    async def space_tables_exist(conn, space_id: str) -> bool:
        """Check if the core data tables exist for a space."""
        t = SparqlSQLSchema.get_table_names(space_id)
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name IN ($1, $2)",
            t['term'], t['rdf_quad'],
        )
        return count == 2

    # ==================================================================
    # Vector index data tables (created dynamically per registered index)
    # ==================================================================

    @staticmethod
    def vec_table_name(space_id: str, index_name: str) -> str:
        """Return the table name for a specific vector index."""
        return f"{space_prefix(space_id)}_vec_{index_name}"

    def create_vector_data_table_sql(
        self, space_id: str, index_name: str, dimensions: int,
        distance_metric: str = "cosine",
    ) -> List[str]:
        """Return SQL to create a vector data table + indexes for a named index.

        Each registered vector index gets its own table with the correct
        dimension and appropriate HNSW index.
        """
        table = self.vec_table_name(space_id, index_name)

        # Map distance metric to pgvector ops class
        ops_map = {
            "cosine": "vector_cosine_ops",
            "l2": "vector_l2_ops",
            "inner_product": "vector_ip_ops",
        }
        ops_class = ops_map.get(distance_metric, "vector_cosine_ops")

        stmts = [
            f'''CREATE TABLE IF NOT EXISTS {table} (
                subject_uuid    UUID NOT NULL,
                context_uuid    UUID NOT NULL,
                embedding       vector({dimensions}) NOT NULL,
                updated_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (subject_uuid, context_uuid)
            )''',
            # HNSW index for ANN vector search
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_vec_{index_name}_hnsw
                ON {table}
                USING hnsw (embedding {ops_class})
                WITH (m = 16, ef_construction = 200)''',
            # Context index for graph-scoped queries
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_vec_{index_name}_ctx
                ON {table} (context_uuid)''',
            # Subject index for joins to rdf_quad
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_vec_{index_name}_subj
                ON {table} (subject_uuid)''',
        ]

        return stmts

    def drop_vector_data_table_sql(self, space_id: str, index_name: str) -> List[str]:
        """Return SQL to drop a vector data table."""
        table = self.vec_table_name(space_id, index_name)
        return [f"DROP TABLE IF EXISTS {table} CASCADE"]

    # ==================================================================
    # FTS data tables (created dynamically per registered FTS index)
    # ==================================================================

    @staticmethod
    def fts_table_name(space_id: str, index_name: str) -> str:
        """Return the table name for a specific FTS index."""
        return f"{space_prefix(space_id)}_fts_{index_name}"

    def create_fts_data_table_sql(
        self, space_id: str, index_name: str, languages: List[str],
    ) -> List[str]:
        """Return SQL to create an FTS data table, indexes, and trigger.

        The trigger automatically computes the ``tsv`` column by concatenating
        ``to_tsvector(lang, search_text)`` for each configured language.
        """
        table = self.fts_table_name(space_id, index_name)
        trigger_fn = f"{space_prefix(space_id)}_fts_{index_name}_tsv_trigger"
        trigger_name = f"trg_{space_prefix(space_id)}_fts_{index_name}_tsv"

        stmts = [
            # Data table
            f'''CREATE TABLE IF NOT EXISTS {table} (
                subject_uuid    UUID NOT NULL,
                context_uuid    UUID NOT NULL,
                search_text     TEXT,
                -- Per-weight texts [A, B, C, D] when the mapping weights a
                -- property above D; NULL otherwise (`fts_weights`).
                search_text_weighted TEXT[],
                tsv             tsvector,
                updated_time    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (subject_uuid, context_uuid)
            )''',
            # GIN index for full-text search
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fts_{index_name}_tsv
                ON {table} USING gin (tsv)''',
            # Context index for graph-scoped queries
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fts_{index_name}_ctx
                ON {table} (context_uuid)''',
            # Subject index for joins
            f'''CREATE INDEX IF NOT EXISTS idx_{space_prefix(space_id)}_fts_{index_name}_subj
                ON {table} (subject_uuid)''',
        ]
        from .fts_languages import has_cjk, tsv_statistics_sql
        if has_cjk(languages):
            # The rarity weights read ANALYZE's element list (`fts_rarity`).
            stmts.append(tsv_statistics_sql(table, languages))

        stmts += self.fts_trigger_sql(space_id, index_name, languages, weighted=True)

        return stmts

    def drop_fts_data_table_sql(self, space_id: str, index_name: str) -> List[str]:
        """Return SQL to drop an FTS data table and its trigger function."""
        table = self.fts_table_name(space_id, index_name)
        trigger_fn = f"{space_prefix(space_id)}_fts_{index_name}_tsv_trigger"
        return [
            f"DROP TABLE IF EXISTS {table} CASCADE",
            f"DROP FUNCTION IF EXISTS {trigger_fn}() CASCADE",
        ]

    def fts_trigger_sql(
        self, space_id: str, index_name: str, languages: List[str],
        *, weighted: bool,
    ) -> List[str]:
        """The tsv trigger function and trigger of an FTS data table.

        `weighted` says the table has `search_text_weighted`; only then may the
        body name it (`fts_weights`). Idempotent: CREATE OR REPLACE, and the
        trigger is dropped and recreated so its column list is current.
        """
        return self.fts_trigger_sql_for_prefix(
            space_prefix(space_id), index_name, languages, weighted=weighted)

    def fts_trigger_sql_for_prefix(
        self, prefix: str, index_name: str, languages: List[str],
        *, weighted: bool,
    ) -> List[str]:
        """`fts_trigger_sql` from the table prefix, for tools that enumerate
        tables rather than spaces (`migrate_fts_field_weights`)."""
        table = f"{prefix}_fts_{index_name}"
        trigger_fn = f"{prefix}_fts_{index_name}_tsv_trigger"
        trigger_name = f"trg_{prefix}_fts_{index_name}_tsv"
        tsv_expr = self._build_tsv_concat_expr(languages, weighted=weighted)
        cols = "search_text, search_text_weighted" if weighted else "search_text"
        return [
            f'''CREATE OR REPLACE FUNCTION {trigger_fn}() RETURNS trigger AS $$
BEGIN
    NEW.tsv := {tsv_expr};
    RETURN NEW;
END
$$ LANGUAGE plpgsql''',
            f'''DROP TRIGGER IF EXISTS {trigger_name} ON {table}''',
            f'''CREATE TRIGGER {trigger_name}
                BEFORE INSERT OR UPDATE OF {cols} ON {table}
                FOR EACH ROW EXECUTE FUNCTION {trigger_fn}()''',
        ]

    @staticmethod
    def _build_tsv_concat_expr(languages: List[str], weighted: bool = False) -> str:
        """The trigger's tsvector of `NEW`, over every language.

        Example for ['english', 'spanish'], unweighted:
            to_tsvector('english'::regconfig, COALESCE(NEW.search_text, ''))
         || to_tsvector('spanish'::regconfig, COALESCE(NEW.search_text, ''))

        `weighted=True` wraps that in a CASE that uses
        `NEW.search_text_weighted` when it is set (`fts_weights.tsv_expr`).
        """
        from .fts_weights import tsv_expr
        return tsv_expr(languages, "NEW.", weighted=weighted,
                        joiner="\n         || ")

    @staticmethod
    def build_tsv_batch_expr(languages: List[str], text_col: str = "search_text",
                             weighted: bool = False) -> str:
        """Build a SQL expression for batch tsvector computation (no NEW. prefix).

        Used by the FTS populator for batch UPDATE after bulk insert.
        Example: to_tsvector('english'::regconfig, COALESCE(search_text, ''))
              || to_tsvector('spanish'::regconfig, COALESCE(search_text, ''))

        `text_col` may be qualified (`t.search_text`); with `weighted=True` the
        weighted column is read through the same qualifier.
        """
        from .fts_languages import tsvector_expr
        if not weighted:
            return tsvector_expr(languages, f"COALESCE({text_col}, '')")
        if not text_col.endswith("search_text"):
            raise ValueError(f"text_col must name search_text, got {text_col!r}")
        from .fts_weights import tsv_expr
        return tsv_expr(languages, text_col[: -len("search_text")], weighted=True)

