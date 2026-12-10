"""
Core Entity Registry implementation.

Async operations using asyncpg, sharing the connection pool
from the space backend.

This class composes domain-specific mixins:
  - ChangeLogMixin:    change log + helpers
  - IdentifierMixin:   external identifier CRUD
  - AliasMixin:        alias CRUD
  - CategoryMixin:     entity category operations
  - LocationMixin:     location types, location CRUD, location categories
  - RelationshipMixin: relationship types, relationship CRUD
  - SameAsMixin:       same-as mappings + entity resolution
  - FuzzyMixin:        near-duplicate detection + cross-worker sync
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

import asyncpg

from vitalgraph.utils.db_retry import with_db_retry

from .entity_alias_ops import AliasMixin
from .entity_category_ops import CategoryMixin
from .entity_changelog_ops import ChangeLogMixin
from .entity_fuzzy import EntityFuzzyIndex, compute_entity_hash
from .placeholder_names import resolve_placeholder_flag
from .entity_fuzzy_pg import EntityFuzzyIndexPG
from .entity_fuzzy_ops import FuzzyMixin
from .entity_identifier_ops import (
    IdentifierClaimed, IdentifierMixin, IdentifierNotDeclared, dedupe_identifier_inputs,
    holder_of, is_declared_violation)
from .entity_identifier_batch_ops import IdentifierBatchMixin
from .entity_location_ops import LocationMixin
from .entity_metadata_ops import MetadataMixin
from .entity_registry_id import generate_entity_id, entity_id_to_uri, uri_to_entity_id
from .entity_registry_schema import EntityRegistrySchema
from .entity_relationship_ops import RelationshipMixin
from .entity_same_as_ops import SameAsMixin
from .entity_registry_vector_populator import EntityRegistryVectorPopulator
from .entity_status import ACTIVE, DELETED, RETRACTED, ENTITY_STATUSES


logger = logging.getLogger(__name__)

# Single source of truth: vitalgraph/entity_registry/entity_status.py. Both the
# code validators and the DB CHECK constraints derive from it.
VALID_ENTITY_STATUSES = ENTITY_STATUSES


def _validate_entity_status(status: Optional[str]) -> None:
    """Reject an unknown entity status. None/'' means 'no filter' and is allowed
    on read paths; a non-empty unknown value raises."""
    if status and status not in VALID_ENTITY_STATUSES:
        raise ValueError(
            f"Invalid entity status: {status}. Must be one of {VALID_ENTITY_STATUSES}")


class EntityRegistryImpl(
    ChangeLogMixin,
    IdentifierMixin,
    IdentifierBatchMixin,
    AliasMixin,
    CategoryMixin,
    LocationMixin,
    RelationshipMixin,
    SameAsMixin,
    FuzzyMixin,
    MetadataMixin,
):
    """
    Core entity registry operations.

    All methods are async and use the shared asyncpg connection pool.
    Domain-specific operations are provided by the mixin base classes.
    """

    def __init__(self, connection_pool: asyncpg.Pool,
                 fuzzy_index: Optional[Union[EntityFuzzyIndex, EntityFuzzyIndexPG]] = None,
                 signal_manager=None, weaviate_index=None):
        """
        Initialize with an asyncpg connection pool.

        Args:
            connection_pool: Shared asyncpg pool from the space backend.
            fuzzy_index: Optional fuzzy index (EntityFuzzyIndex for Redis/memory,
                         EntityFuzzyIndexPG for PostgreSQL backend).
            signal_manager: Optional SignalManager for cross-worker fuzzy sync.
            weaviate_index: Deprecated, ignored. Kept for backward compat.
        """
        self.pool = connection_pool
        self.schema = EntityRegistrySchema()
        self.fuzzy_index = fuzzy_index
        self.signal_manager = signal_manager
        # PG-native vector/FTS/geo populator — lazy-initialised so it
        # tolerates missing vector tables gracefully.
        self._vector_populator: Optional[EntityRegistryVectorPopulator] = None
        self._vector_populator_checked = False

    # ------------------------------------------------------------------
    # Schema initialization
    # ------------------------------------------------------------------

    @with_db_retry()
    async def ensure_tables(self) -> bool:
        """Verify that entity registry tables exist. Does NOT create or modify schema.

        Run apps/entity_registry/migrate.py to create tables and apply migrations.
        """
        try:
            async with self.pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                    "WHERE table_name = 'entity')"
                )
                if not exists:
                    raise RuntimeError(
                        "Entity registry tables not found. "
                        "Run 'python apps/entity_registry/migrate.py' to create them."
                    )
            logger.info("Entity registry tables verified")

            # Initialize fuzzy index if configured
            if self.fuzzy_index:
                if isinstance(self.fuzzy_index, EntityFuzzyIndexPG):
                    # PostgreSQL backend: band tables persist across restarts
                    # and scoring metadata is lazy-loaded per query, so an
                    # already-populated index needs no startup work. Only
                    # build when the tables are empty (first-time setup).
                    try:
                        count = await self.fuzzy_index.initialize(
                            self.pool, skip_if_populated=True,
                        )
                        if count:
                            logger.info(f"Entity fuzzy index (PG) built {count} entities")
                    except Exception as e:
                        logger.error(f"Failed to initialize entity fuzzy index (PG): {e}")
                elif self.fuzzy_index.storage_config:
                    # Persistent backend (Redis/MemoryDB): skip bulk init at
                    # startup — the index is populated by the standalone
                    # sync_fuzzy_index.py script. Just mark as initialized
                    # so incremental updates via add_entity/remove_entity work.
                    self.fuzzy_index._initialized = True
                    logger.info("Entity fuzzy index: using existing MemoryDB data "
                                "(run sync_fuzzy_index.py for full sync)")
                else:
                    # In-memory backend: must load from DB on every startup
                    try:
                        count = await self.fuzzy_index.initialize(self.pool)
                        logger.info(f"Entity fuzzy index loaded {count} entities")
                    except Exception as e:
                        logger.error(f"Failed to initialize entity fuzzy index: {e}")

            return True
        except Exception as e:
            logger.error(f"Failed to ensure entity registry tables: {e}")
            return False

    # ------------------------------------------------------------------
    # Entity Type operations
    # ------------------------------------------------------------------

    @with_db_retry()
    async def list_entity_types(self) -> List[Dict[str, Any]]:
        """List all entity types."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT type_id, type_key, type_label, type_description, created_time, updated_time "
                "FROM entity_type ORDER BY type_id"
            )
            return [dict(r) for r in rows]

    @with_db_retry()
    async def create_entity_type(self, type_key: str, type_label: str,
                                 type_description: Optional[str] = None) -> Dict[str, Any]:
        """Create a new entity type."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO entity_type (type_key, type_label, type_description) "
                "VALUES ($1, $2, $3) RETURNING *",
                type_key, type_label, type_description
            )
            await self._log_change(conn, None, 'entity_type_created', {
                'type_key': type_key, 'type_label': type_label
            })
            return dict(row)

    async def _get_entity_type_id(self, conn, type_key: str) -> Optional[int]:
        """Resolve type_key to type_id."""
        return await conn.fetchval(
            "SELECT type_id FROM entity_type WHERE type_key = $1", type_key
        )

    # ------------------------------------------------------------------
    # Entity CRUD
    # ------------------------------------------------------------------

    @with_db_retry()
    async def create_entity(
        self,
        type_key: str,
        primary_name: str,
        description: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        locality: Optional[str] = None,
        website: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        created_by: Optional[str] = None,
        notes: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        aliases: Optional[List[Dict[str, Any]]] = None,
        identifiers: Optional[List[Dict[str, Any]]] = None,
        locations: Optional[List[Dict[str, Any]]] = None,
        is_placeholder_name: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Create a new entity with a generated unique ID.

        `is_placeholder_name`: whether `primary_name` is an upstream placeholder
        that must stay out of the fuzzy index (`issues/249`). None lets the
        known-format policy decide; the resolved value is stored.

        Optionally creates initial aliases, identifiers, and locations
        in the same transaction.

        Returns:
            Entity dict including entity_id and entity_uri.

        Raises:
            ValueError: If type_key is invalid.
            IdentifierClaimed: If an identifier is DECLARED unique and another
                entity already holds its value (`issues/227`).
        """
        create_kwargs = dict(
            description=description, country=country, region=region,
            locality=locality, website=website, latitude=latitude,
            longitude=longitude, created_by=created_by, notes=notes,
            metadata=metadata, aliases=aliases, identifiers=identifiers,
            locations=locations, is_placeholder_name=is_placeholder_name)
        type_id = None
        async with self.pool.acquire() as conn:
            try:
                async with conn.transaction():
                    type_id = await self._get_entity_type_id(conn, type_key)
                    if type_id is None:
                        raise ValueError(f"Unknown entity type: {type_key}")
                    entity, alias_list = await self._insert_entity_rows(
                        conn, type_id, type_key, primary_name, **create_kwargs)
                    # Inside the transaction, as before `issues/227` split this
                    # out: a fuzzy-index failure still rolls the entity back.
                    await self._after_entity_created(entity, type_key, alias_list)
                    return entity
            except Exception as e:
                if not is_declared_violation(e):
                    raise
                raise await self._claimed_from(conn, identifiers, type_id) from None

    async def _claimed_from(self, conn, identifiers, type_id) -> IdentifierClaimed:
        """Which of a create's identifiers lost to a declaration, and to whom."""
        for ident in identifiers or []:
            ns = ident.get('identifier_namespace')
            val = ident.get('identifier_value')
            holder = await holder_of(conn, ns, val, type_id)
            if holder:
                return IdentifierClaimed(ns, val, holder)
        return IdentifierClaimed("?", "?", None)

    async def _insert_entity_rows(
        self, conn, type_id: int, type_key: str, primary_name: str, *,
        description=None, country=None, region=None, locality=None,
        website=None, latitude=None, longitude=None, created_by=None,
        notes=None, metadata=None, aliases=None, identifiers=None,
        locations=None, is_placeholder_name=None,
    ):
        """The entity's ROWS, on the caller's connection and transaction.

        Everything a rollback undoes — and nothing else. The fuzzy index, the
        NOTIFY and the vector sync are `_after_entity_created`, so a caller that
        may still roll back (`resolve_or_create_entity`'s losers) never leaves
        them describing an entity that does not exist. Returns
        (entity, alias_list).
        """
        metadata_json = json.dumps(metadata) if metadata else '{}'

        # Generate unique ID with retry on collision
        entity_id = None
        for _ in range(5):
            candidate = generate_entity_id()
            exists = await conn.fetchval(
                "SELECT 1 FROM entity WHERE entity_id = $1", candidate
            )
            if not exists:
                entity_id = candidate
                break
        if entity_id is None:
            raise RuntimeError("Failed to generate unique entity ID after 5 attempts")

        # Resolved once and stored (`issues/249`): the writer's statement, or the
        # known-format policy. Every index path then reads the stored value.
        placeholder = resolve_placeholder_flag(primary_name, is_placeholder_name)

        # Compute fuzzy hash from the fields that will be indexed
        alias_list = []
        for a in (aliases or []):
            a_name = a.get('alias_name', a.get('name', ''))
            alias_list.append({
                'alias_name': a_name,
                'is_placeholder_name': resolve_placeholder_flag(
                    a_name, a.get('is_placeholder_name')),
            })
        fuzzy_hash = compute_entity_hash({
            'type_key': type_key, 'primary_name': primary_name,
            'is_placeholder_name': placeholder,
            'country': country, 'region': region, 'locality': locality,
            'aliases': alias_list,
        })

        row = await conn.fetchrow(
            "INSERT INTO entity (entity_id, entity_type_id, primary_name, description, "
            "country, region, locality, website, latitude, longitude, "
            "metadata, created_by, notes, fuzzy_hash, is_placeholder_name) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12, $13, $14, $15) "
            "RETURNING *",
            entity_id, type_id, primary_name, description,
            country, region, locality, website, latitude, longitude,
            metadata_json, created_by, notes, fuzzy_hash, placeholder
        )
        entity = dict(row)
        entity['entity_uri'] = entity_id_to_uri(entity_id)

        await self._log_change(conn, entity_id, 'entity_created', {
            'type_key': type_key, 'primary_name': primary_name
        }, changed_by=created_by)

        # Create initial aliases
        if aliases:
            for alias_data in aliases:
                await self._insert_alias(conn, entity_id, **alias_data)

        # Create initial identifiers. A value listed twice in the request becomes
        # one row (first occurrence wins, `is_primary` if any had it): the new
        # entity holds nothing else, so this is the only same-entity duplicate
        # possible, with or without the per-entity index.
        if identifiers:
            for ident_data in dedupe_identifier_inputs(identifiers):
                await self._insert_identifier(conn, entity_id, **ident_data)

        # Create initial locations
        if locations:
            for loc_data in locations:
                loc_type_key = loc_data.pop('location_type_key', None)
                if loc_type_key:
                    await self._insert_location(
                        conn, entity_id, loc_type_key,
                        created_by=created_by, **loc_data,
                    )
        return entity, alias_list

    async def _after_entity_created(self, entity: Dict[str, Any], type_key: str,
                                    alias_list: List[Dict[str, Any]]) -> None:
        """Fuzzy index, the change NOTIFY, and the PG vector/FTS/geo sync."""
        entity_id = entity['entity_id']
        if self.fuzzy_index:
            entity_for_index = dict(entity)
            entity_for_index['type_key'] = type_key
            entity_for_index['aliases'] = alias_list
            if isinstance(self.fuzzy_index, EntityFuzzyIndexPG):
                await self.fuzzy_index.add_entity(entity_id, entity_for_index)
            else:
                await self.fuzzy_index.async_add_entity(entity_id, entity_for_index)
            await self._notify_fuzzy_change('add', entity_id)

        # Sync to PG vector/FTS/geo tables
        await self._pg_sync_entity(entity_id)

    async def is_identifier_declared(self, conn, namespace: str, type_id: int) -> bool:
        """Is (namespace, type) DECLARED unique — i.e. does its VALID index exist?

        The index, not the schema list, is the authority: a declaration is in
        force exactly when the database enforces it. A failed CONCURRENTLY build
        leaves an INVALID index, which enforces nothing, so validity is checked.
        """
        type_key = await conn.fetchval(
            "SELECT type_key FROM entity_type WHERE type_id = $1", type_id)
        if type_key is None:
            return False
        name = EntityRegistrySchema.declared_index_name(type_key, namespace)
        return bool(await conn.fetchval(
            "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
            "WHERE c.relname = $1", name))

    async def resolve_or_create_entity(
        self, namespace: str, value: str, type_key: str, primary_name: str,
        **create_kwargs,
    ):
        """The entity holding `namespace:value`, or a new one holding it (`issues/227`).

        Returns (entity, created). GET-OR-CREATE, NOT UPSERT: when the entity
        exists, every creation argument — `primary_name`, `country`, `website`,
        aliases, the rest — is IGNORED, not merged. The pair must be DECLARED
        unique (`IdentifierNotDeclared` otherwise): for an undeclared pair an
        identifier legitimately names several entities, and choosing one is
        the defect this exists to stop.

        CONCURRENT CALLERS CONVERGE ON ONE ENTITY, with no lock: the declaration
        is a unique index, so of N callers that all miss the lookup and insert,
        N-1 BLOCK inside their identifier INSERT until the first commits, then
        fail with a unique violation; their transactions roll back their minted
        entity, and they read the winner's. If the winner rolls back instead, a
        waiter's insert succeeds and it becomes the winner. Relies on READ
        COMMITTED, the default. The fuzzy index and vector sync run only for the
        entity that won (`_after_entity_created`).
        """
        identifiers = [dict(i) for i in (create_kwargs.pop('identifiers', None) or [])]
        if not any(i.get('identifier_namespace') == namespace
                   and i.get('identifier_value') == value for i in identifiers):
            identifiers.insert(0, {'identifier_namespace': namespace,
                                   'identifier_value': value, 'is_primary': True})
        async with self.pool.acquire() as conn:
            type_id = await self._get_entity_type_id(conn, type_key)
            if type_id is None:
                raise ValueError(f"Unknown entity type: {type_key}")
            if not await self.is_identifier_declared(conn, namespace, type_id):
                raise IdentifierNotDeclared(
                    f"({type_key}, {namespace}) is not declared unique, so an "
                    f"identifier can name several entities and there is nothing to "
                    f"resolve to. Declare it in this database "
                    f"(declare_unique_identifiers.py --apply {type_key}:{namespace}) "
                    f"once its duplicates are merged.")
            holder = await holder_of(conn, namespace, value, type_id)
            if holder:
                return await self.get_entity(holder), False
            try:
                async with conn.transaction():
                    entity, alias_list = await self._insert_entity_rows(
                        conn, type_id, type_key, primary_name,
                        identifiers=identifiers, **create_kwargs)
            except Exception as e:
                if not is_declared_violation(e):
                    raise
                # Lost the race: our entity never existed. Read the winner's.
                holder = await holder_of(conn, namespace, value, type_id)
                if holder is None:      # pragma: no cover - the winner rolled back too
                    raise
                return await self.get_entity(holder), False
        await self._after_entity_created(entity, type_key, alias_list)
        return await self.get_entity(entity['entity_id']), True

    @with_db_retry()
    async def get_entity(self, entity_id: str) -> Optional[Dict[str, Any]]:
        """
        Get entity by ID, including type info, identifiers, aliases,
        locations, and relationships.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT e.*, et.type_key, et.type_label "
                "FROM entity e JOIN entity_type et ON e.entity_type_id = et.type_id "
                "WHERE e.entity_id = $1",
                entity_id
            )
            if row is None:
                return None

            entity = dict(row)
            entity['entity_uri'] = entity_id_to_uri(entity_id)

            # Ensure metadata is a dict
            md = entity.get('metadata')
            if isinstance(md, str):
                entity['metadata'] = json.loads(md)
            elif md is None:
                entity['metadata'] = {}

            # Fetch identifiers
            ident_rows = await conn.fetch(
                f"SELECT * FROM entity_identifier WHERE entity_id = $1 AND status != '{RETRACTED}' "
                "ORDER BY identifier_namespace, identifier_id",
                entity_id
            )
            entity['identifiers'] = [dict(r) for r in ident_rows]

            # Fetch aliases
            alias_rows = await conn.fetch(
                f"SELECT * FROM entity_alias WHERE entity_id = $1 AND status != '{RETRACTED}' "
                "ORDER BY alias_type, alias_id",
                entity_id
            )
            entity['aliases'] = [dict(r) for r in alias_rows]

            # Fetch active locations (with is_active from view)
            loc_rows = await conn.fetch(
                "SELECT lv.*, lt.type_key AS location_type_key, "
                "lt.type_label AS location_type_label "
                "FROM entity_location_view lv "
                "JOIN entity_location_type lt ON lv.location_type_id = lt.location_type_id "
                f"WHERE lv.entity_id = $1 AND lv.status = '{ACTIVE}' "
                "ORDER BY lv.is_primary DESC, lv.location_id",
                entity_id
            )
            locations = []
            for lr in loc_rows:
                loc = dict(lr)
                cat_rows = await conn.fetch(
                    "SELECT c.category_key, c.category_label "
                    "FROM entity_location_category_map lcm "
                    "JOIN category c ON lcm.category_id = c.category_id "
                    f"WHERE lcm.location_id = $1 AND lcm.status = '{ACTIVE}' "
                    "ORDER BY c.category_key",
                    loc['location_id']
                )
                loc['categories'] = [dict(r) for r in cat_rows]
                locations.append(loc)
            entity['locations'] = locations

            # Fetch current relationships (from view)
            rel_rows = await conn.fetch(
                "SELECT rv.*, rt.type_key AS relationship_type_key, "
                "rt.type_label AS relationship_type_label, rt.inverse_key "
                "FROM entity_relationship_view rv "
                "JOIN relationship_type rt ON rv.relationship_type_id = rt.relationship_type_id "
                "WHERE (rv.entity_source = $1 OR rv.entity_destination = $1) "
                "AND rv.is_current = TRUE "
                "ORDER BY rv.relationship_id",
                entity_id
            )
            entity['relationships'] = [dict(r) for r in rel_rows]

            return entity

    @with_db_retry()
    async def get_entities(self, entity_ids: List[str]) -> List[Dict[str, Any]]:
        """`get_entity` for many ids: the same dicts, in the given order, missing ids skipped.

        Each of `get_entity`'s sub-queries runs once with `= ANY($1)` and is grouped
        here, so the cost is fixed in the number of ids (R5), not one round of
        queries per entity.
        """
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return []
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT e.*, et.type_key, et.type_label "
                "FROM entity e JOIN entity_type et ON e.entity_type_id = et.type_id "
                "WHERE e.entity_id = ANY($1::varchar[])", ids)
            by_id: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                entity = dict(row)
                entity['entity_uri'] = entity_id_to_uri(entity['entity_id'])
                md = entity.get('metadata')
                if isinstance(md, str):
                    entity['metadata'] = json.loads(md)
                elif md is None:
                    entity['metadata'] = {}
                entity['identifiers'] = []
                entity['aliases'] = []
                entity['locations'] = []
                entity['relationships'] = []
                by_id[entity['entity_id']] = entity
            found = list(by_id)
            if not found:
                return []

            for r in await conn.fetch(
                    f"SELECT * FROM entity_identifier WHERE entity_id = ANY($1::varchar[]) "
                    f"AND status != '{RETRACTED}' "
                    "ORDER BY entity_id, identifier_namespace, identifier_id", found):
                by_id[r['entity_id']]['identifiers'].append(dict(r))

            for r in await conn.fetch(
                    f"SELECT * FROM entity_alias WHERE entity_id = ANY($1::varchar[]) "
                    f"AND status != '{RETRACTED}' "
                    "ORDER BY entity_id, alias_type, alias_id", found):
                by_id[r['entity_id']]['aliases'].append(dict(r))

            loc_rows = await conn.fetch(
                "SELECT lv.*, lt.type_key AS location_type_key, "
                "lt.type_label AS location_type_label "
                "FROM entity_location_view lv "
                "JOIN entity_location_type lt ON lv.location_type_id = lt.location_type_id "
                f"WHERE lv.entity_id = ANY($1::varchar[]) AND lv.status = '{ACTIVE}' "
                "ORDER BY lv.entity_id, lv.is_primary DESC, lv.location_id", found)
            cats: Dict[int, List[Dict[str, Any]]] = {}
            if loc_rows:
                for r in await conn.fetch(
                        "SELECT lcm.location_id, c.category_key, c.category_label "
                        "FROM entity_location_category_map lcm "
                        "JOIN category c ON lcm.category_id = c.category_id "
                        f"WHERE lcm.location_id = ANY($1::int[]) AND lcm.status = '{ACTIVE}' "
                        "ORDER BY lcm.location_id, c.category_key",
                        [lr['location_id'] for lr in loc_rows]):
                    cats.setdefault(r['location_id'], []).append(
                        {'category_key': r['category_key'],
                         'category_label': r['category_label']})
            for lr in loc_rows:
                loc = dict(lr)
                loc['categories'] = cats.get(loc['location_id'], [])
                by_id[loc['entity_id']]['locations'].append(loc)

            rel_rows = await conn.fetch(
                "SELECT rv.*, rt.type_key AS relationship_type_key, "
                "rt.type_label AS relationship_type_label, rt.inverse_key "
                "FROM entity_relationship_view rv "
                "JOIN relationship_type rt ON rv.relationship_type_id = rt.relationship_type_id "
                "WHERE (rv.entity_source = ANY($1::varchar[]) "
                "OR rv.entity_destination = ANY($1::varchar[])) "
                "AND rv.is_current = TRUE "
                "ORDER BY rv.relationship_id", found)
            for r in rel_rows:
                for eid in {r['entity_source'], r['entity_destination']}:
                    if eid in by_id:
                        by_id[eid]['relationships'].append(dict(r))

        return [by_id[i] for i in ids if i in by_id]

    @with_db_retry()
    async def get_entity_by_uri(self, uri: str) -> Optional[Dict[str, Any]]:
        """Get entity by URN (urn:entity:<id>)."""
        entity_id = uri_to_entity_id(uri)
        return await self.get_entity(entity_id)

    @with_db_retry()
    async def update_entity(
        self,
        entity_id: str,
        primary_name: Optional[str] = None,
        description: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        locality: Optional[str] = None,
        website: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        status: Optional[str] = None,
        updated_by: Optional[str] = None,
        notes: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        verified: Optional[bool] = None,
        verified_by: Optional[str] = None,
        is_placeholder_name: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Update entity fields. Only provided (non-None) fields are updated.

        `is_placeholder_name` (`issues/249`): set explicitly to correct the
        stored decision — e.g. a real name the policy misread. A new
        `primary_name` without it is re-resolved by the known-format policy.
        Either change re-indexes the entity.

        Returns:
            Updated entity dict, or None if entity not found.
        """
        # Build dynamic SET clause
        fields = {}
        if primary_name is not None:
            fields['primary_name'] = primary_name
        if is_placeholder_name is not None or primary_name is not None:
            fields['is_placeholder_name'] = resolve_placeholder_flag(
                primary_name, is_placeholder_name)
        if description is not None:
            fields['description'] = description
        if country is not None:
            fields['country'] = country
        if region is not None:
            fields['region'] = region
        if locality is not None:
            fields['locality'] = locality
        if website is not None:
            fields['website'] = website
        if latitude is not None:
            fields['latitude'] = latitude
        if longitude is not None:
            fields['longitude'] = longitude
        if status is not None:
            _validate_entity_status(status)
            fields['status'] = status
        if notes is not None:
            fields['notes'] = notes
        if metadata is not None:
            fields['metadata'] = json.dumps(metadata)
        if verified is not None:
            fields['verified'] = verified
            if verified:
                fields['verified_by'] = verified_by or updated_by
                fields['verified_time'] = datetime.now(timezone.utc)

        if not fields:
            return await self.get_entity(entity_id)

        fields['updated_time'] = datetime.now(timezone.utc)

        set_parts = []
        values = []
        for i, (col, val) in enumerate(fields.items(), 1):
            cast = '::jsonb' if col == 'metadata' else ''
            set_parts.append(f"{col} = ${i}{cast}")
            values.append(val)

        values.append(entity_id)
        param_idx = len(values)

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                result = await conn.execute(
                    f"UPDATE entity SET {', '.join(set_parts)} WHERE entity_id = ${param_idx}",
                    *values
                )

                if result == 'UPDATE 0':
                    return None

                await self._log_change(conn, entity_id, 'entity_updated', {
                    'fields': list(fields.keys())
                }, changed_by=updated_by)

        updated = await self.get_entity(entity_id)

        # Refresh fuzzy index and hash if name or location fields changed
        fuzzy_fields = {'primary_name', 'country', 'region', 'locality',
                        'is_placeholder_name'}
        if updated and fuzzy_fields & set(fields.keys()):
            new_hash = compute_entity_hash(updated)
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE entity SET fuzzy_hash = $1 WHERE entity_id = $2",
                    new_hash, entity_id
                )
            if self.fuzzy_index:
                if isinstance(self.fuzzy_index, EntityFuzzyIndexPG):
                    await self.fuzzy_index.add_entity(entity_id, updated)
                else:
                    await self.fuzzy_index.async_add_entity(entity_id, updated)
                await self._notify_fuzzy_change('add', entity_id)

        # Sync to PG vector/FTS/geo tables
        await self._pg_sync_entity(entity_id)

        return updated

    @with_db_retry()
    async def delete_entity(self, entity_id: str, deleted_by: Optional[str] = None,
                            comment: Optional[str] = None) -> bool:
        f"""
        Soft-delete an entity (set status='{DELETED}').

        Returns:
            True if entity was found and deleted, False otherwise.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                result = await conn.execute(
                    f"UPDATE entity SET status = '{DELETED}', updated_time = $1 WHERE entity_id = $2 AND status != '{DELETED}'",
                    datetime.now(timezone.utc), entity_id
                )
                if result == 'UPDATE 0':
                    return False

                await self._log_change(conn, entity_id, 'entity_deleted', None,
                                       changed_by=deleted_by, comment=comment)

                # Remove from fuzzy index and notify other workers
                if self.fuzzy_index:
                    if isinstance(self.fuzzy_index, EntityFuzzyIndexPG):
                        await self.fuzzy_index.remove_entity(entity_id)
                    else:
                        await self.fuzzy_index.async_remove_entity(entity_id)
                    await self._notify_fuzzy_change('remove', entity_id)

                # Remove from PG vector/FTS/geo tables
                await self._pg_delete_entity(entity_id)

                return True

    # ------------------------------------------------------------------
    # PG vector/FTS/geo auto-sync helpers
    # ------------------------------------------------------------------

    def _get_vector_populator(self) -> Optional[EntityRegistryVectorPopulator]:
        """Lazily create the vector populator, tolerating missing tables."""
        if self._vector_populator is not None:
            return self._vector_populator
        if self._vector_populator_checked:
            return None
        self._vector_populator_checked = True
        try:
            self._vector_populator = EntityRegistryVectorPopulator(self.pool)
            logger.info("Entity registry vector populator initialised")
        except Exception as e:
            logger.debug("Vector populator not available (tables may not exist): %s", e)
        return self._vector_populator

    async def _pg_sync_entity(self, entity_id: str) -> None:
        """Sync a single entity to PG vector/FTS/geo tables (non-blocking)."""
        pop = self._get_vector_populator()
        if pop is None:
            return
        try:
            await pop.sync_entity(entity_id)
        except Exception as e:
            logger.warning("_pg_sync_entity(%s) failed: %s", entity_id, e)

    async def _pg_delete_entity(self, entity_id: str) -> None:
        """Remove an entity from PG vector/FTS/geo tables (non-blocking)."""
        pop = self._get_vector_populator()
        if pop is None:
            return
        try:
            await pop.delete_entity_all(entity_id)
        except Exception as e:
            logger.warning("_pg_delete_entity(%s) failed: %s", entity_id, e)

    async def _pg_sync_location(self, location_id: int) -> None:
        """Sync a single location to PG vector/FTS/geo tables (non-blocking)."""
        pop = self._get_vector_populator()
        if pop is None:
            return
        try:
            await pop.sync_location(location_id)
        except Exception as e:
            logger.warning("_pg_sync_location(%d) failed: %s", location_id, e)

    async def _pg_delete_location(self, location_id: int) -> None:
        """Remove a location from PG vector/FTS/geo tables (non-blocking)."""
        pop = self._get_vector_populator()
        if pop is None:
            return
        try:
            await pop.delete_location(location_id)
        except Exception as e:
            logger.warning("_pg_delete_location(%d) failed: %s", location_id, e)

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    @with_db_retry()
    async def purge_deleted_entities(
        self, primary_name: Optional[str] = None,
    ) -> int:
        """Permanently remove soft-deleted entities. Returns the row count.

        Deliberately **not** exposed through the REST API — destroying audit
        rows is a maintenance action, not something a caller should be able to
        trigger over HTTP. Intended for test-stack hygiene and admin use.

        ``delete_entity`` is a soft delete, so tombstones accumulate for the
        life of the database — one per delete, forever, with no way to clear
        them (issues/035 measured 426 against 2 live rows). Most dependent
        tables are ``ON DELETE CASCADE``, but ``entity_same_as`` is
        ``NO ACTION`` and will block the delete, so its rows go first.

        ``entity_change_log`` is ``ON DELETE SET NULL`` and is left in place —
        the audit trail outliving the row is the intended behaviour.

        Args:
            primary_name: purge only tombstones with this exact name; ``None``
                purges every tombstone.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if primary_name is None:
                    target = "SELECT entity_id FROM entity WHERE status = $1"
                    args = [DELETED]
                else:
                    target = ("SELECT entity_id FROM entity "
                              "WHERE status = $1 AND primary_name = $2")
                    args = [DELETED, primary_name]

                # entity_same_as does not cascade — clear both directions
                # first or the delete below fails on the FK.
                await conn.execute(
                    f"DELETE FROM entity_same_as WHERE source_entity_id IN ({target}) "
                    f"OR target_entity_id IN ({target})", *args)

                result = await conn.execute(
                    f"DELETE FROM entity WHERE entity_id IN ({target})", *args)

        # asyncpg returns e.g. "DELETE 28"
        try:
            count = int(str(result).split()[-1])
        except (ValueError, IndexError):
            count = 0
        logger.info(
            "Purged %d soft-deleted entit%s%s", count,
            "y" if count == 1 else "ies",
            f" named {primary_name!r}" if primary_name else "")
        return count

    async def search_entities(
        self,
        query: Optional[str] = None,
        type_key: Optional[str] = None,
        country: Optional[str] = None,
        region: Optional[str] = None,
        status: Optional[str] = 'active',
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Search/list entities with filters and pagination.

        Name search uses ILIKE on primary_name and alias_name.

        Returns:
            Tuple of (entities list, total count).
        """
        # Reject an unknown status rather than silently returning zero rows —
        # matches update_entity's validation (inconsistency #3).
        _validate_entity_status(status)

        conditions = []
        params = []
        param_idx = 0

        if status:
            param_idx += 1
            conditions.append(f"e.status = ${param_idx}")
            params.append(status)
        else:
            # An explicit empty status means "no particular status", not
            # "include the graveyard". Soft-deleted rows are excluded unless
            # asked for by name (status='{DELETED}').
            #
            # The old reading — falsy status, no filter at all — is what made
            # the e2e registry cleanup subtly wrong: it paged through
            # tombstones looking for live rows, and once 20 tombstones preceded
            # the live one, cleanup silently did nothing (issues/022, 035).
            conditions.append(f"e.status != '{DELETED}'")

        if type_key:
            param_idx += 1
            conditions.append(f"et.type_key = ${param_idx}")
            params.append(type_key)

        if country:
            param_idx += 1
            conditions.append(f"e.country ILIKE ${param_idx}")
            params.append(f"%{country}%")

        if region:
            param_idx += 1
            conditions.append(f"e.region ILIKE ${param_idx}")
            params.append(f"%{region}%")

        if query:
            param_idx += 1
            query_param = f"%{query}%"
            conditions.append(
                f"(e.primary_name ILIKE ${param_idx} OR "
                f"EXISTS (SELECT 1 FROM entity_alias ea WHERE ea.entity_id = e.entity_id "
                f"AND ea.status != '{RETRACTED}' AND ea.alias_name ILIKE ${param_idx}))"
            )
            params.append(query_param)

        where = "WHERE " + " AND ".join(conditions) if conditions else ""

        async with self.pool.acquire() as conn:
            # Count
            count_sql = (
                f"SELECT COUNT(DISTINCT e.entity_id) FROM entity e "
                f"JOIN entity_type et ON e.entity_type_id = et.type_id {where}"
            )
            total = await conn.fetchval(count_sql, *params)

            # Fetch page
            offset = (page - 1) * page_size
            param_idx += 1
            params.append(page_size)
            limit_param = param_idx
            param_idx += 1
            params.append(offset)
            offset_param = param_idx

            data_sql = (
                f"SELECT DISTINCT e.*, et.type_key, et.type_label FROM entity e "
                f"JOIN entity_type et ON e.entity_type_id = et.type_id {where} "
                f"ORDER BY e.primary_name "
                f"LIMIT ${limit_param} OFFSET ${offset_param}"
            )
            rows = await conn.fetch(data_sql, *params)

            entities = []
            for row in rows:
                entity = dict(row)
                entity['entity_uri'] = entity_id_to_uri(entity['entity_id'])
                entities.append(entity)

            return entities, total

    @with_db_retry()
    async def list_entities(
        self,
        type_key: Optional[str] = None,
        status: Optional[str] = 'active',
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Convenience wrapper around search_entities with no text query."""
        return await self.search_entities(
            type_key=type_key, status=status, page=page, page_size=page_size
        )
