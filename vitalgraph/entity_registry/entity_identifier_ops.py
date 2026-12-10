"""
Identifier operations mixin for the Entity Registry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional
from .entity_status import ACTIVE, DELETED, RETRACTED

if TYPE_CHECKING:
    import asyncpg


DECLARED_INDEX_PREFIX = "uq_ident_"

# Per-entity uniqueness: at most one ACTIVE row per (entity, namespace, value).
# Built per database by `apps/entity_registry/per_entity_unique_identifiers.py`,
# never at startup. NOT `uq_ident_*` (`is_declared_violation` would read its
# violations as claims by another entity) and NOT `uq_entity_ns_value_active`
# (`MIGRATIONS` drops that name on every start).
PER_ENTITY_INDEX = "ux_identifier_entity_ns_value_active"
PER_ENTITY_INDEX_SQL = (
    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {PER_ENTITY_INDEX} "
    "ON entity_identifier (entity_id, identifier_namespace, identifier_value) "
    f"WHERE status = '{ACTIVE}'")

# Column widths of entity_identifier (VARCHAR(255) / VARCHAR(500)). Checked
# before writing so an over-long value is an `invalid_request`, not a DataError.
MAX_NAMESPACE_LEN = 255
MAX_VALUE_LEN = 500

# Seed for the transaction-scoped advisory lock that serializes check-then-insert
# of one (entity, namespace, value) while the per-entity index isn't valid.
_ADD_LOCK_SEED = 0x7265674944          # "regID"


class IdentifierInputInvalid(ValueError):
    """An identifier write the caller must fix: bad namespace / value, unknown or deleted
    entity. A `ValueError` subclass so existing callers keep catching it; batch code
    catches THIS, so an unrelated internal ValueError is never reported as the
    caller's fault."""


def validate_identifier_input(namespace: Optional[str], value: Optional[str]) -> None:
    """Reject an identifier the table can't hold, as a ValueError (`invalid_request`)."""
    if not namespace or not str(namespace).strip():
        raise IdentifierInputInvalid("identifier_namespace is required")
    if value is None or str(value) == "":
        raise IdentifierInputInvalid("identifier_value is required")
    if len(namespace) > MAX_NAMESPACE_LEN:
        raise IdentifierInputInvalid(f"identifier_namespace is longer than {MAX_NAMESPACE_LEN} characters")
    if len(value) > MAX_VALUE_LEN:
        raise IdentifierInputInvalid(f"identifier_value is longer than {MAX_VALUE_LEN} characters")


def dedupe_identifier_inputs(identifiers, ns_key: str = 'identifier_namespace',
                             value_key: str = 'identifier_value'):
    """One entry per (namespace, value), first occurrence wins, `is_primary` if any had it.

    For writers that create a NEW entity's identifiers (`create_entity`, the
    JSONL import): a new entity holds nothing yet, so a value listed twice in
    one request is the only way it could get two active rows.
    """
    out, seen = [], {}
    for ident in identifiers or []:
        key = (ident.get(ns_key), ident.get(value_key))
        if key in seen:
            if ident.get('is_primary'):
                seen[key]['is_primary'] = True
            continue
        entry = dict(ident)
        seen[key] = entry
        out.append(entry)
    return out


class IdentifierStoreFailed(Exception):
    """An add could not be completed for a database reason; nothing was written.

    Reported as `store_failed` (retryable), never as an error. Raised when the
    row an add conflicted with is gone again on the second read-back.
    """


def is_per_entity_violation(exc: BaseException) -> bool:
    """Is this a unique violation of the per-entity index (building, invalid or valid)?"""
    import asyncpg as _asyncpg
    return (isinstance(exc, _asyncpg.UniqueViolationError)
            and str(getattr(exc, 'constraint_name', '') or '') == PER_ENTITY_INDEX)


async def per_entity_index_valid(conn) -> bool:
    """Is the per-entity index VALID, so `ON CONFLICT` can name it as arbiter?

    Checked on every call, not cached: a server must pick up an index an
    operator builds while it runs. Building or invalid → False: the index may
    still reject a duplicate insert, which `_try_add` handles.
    """
    return bool(await conn.fetchval(
        "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
        "WHERE c.relname = $1", PER_ENTITY_INDEX))


class IdentifierClaimed(ValueError):
    """A DECLARED-unique identifier is already held by another entity (`issues/227`).

    A domain outcome, not a fault: answered in a 200 body naming the entity that
    holds the value, so the caller can use that entity instead of minting a
    duplicate. Raised by every write path, because the declaration is a unique
    index and the database enforces it whoever writes.
    """

    def __init__(self, namespace: str, value: str, holder: Optional[str]):
        self.namespace = namespace
        self.value = value
        self.holder = holder
        super().__init__(
            f"{namespace} {value!r} is declared unique and is already held by entity "
            f"{holder}; nothing was written")


class IdentifierAlreadyHeld(IdentifierClaimed):
    """The entity already holds this value: the add is a no-op (G2).

    A subclass of `IdentifierClaimed` with `holder` = the entity itself, so a
    caller that only knows "claimed" still gets the holder; `identifier` is the
    existing active row, which a caller can return instead of a new one.
    """

    def __init__(self, identifier: Dict[str, Any]):
        self.identifier = identifier
        super().__init__(identifier['identifier_namespace'], identifier['identifier_value'],
                         identifier['entity_id'])
        self.args = (f"entity {identifier['entity_id']} already holds "
                     f"{identifier['identifier_namespace']} {identifier['identifier_value']!r}; "
                     f"nothing was written",)


class IdentifierNotDeclared(ValueError):
    """`resolve_or_create_entity` on a pair that is not declared unique (`issues/227`).

    It refuses rather than guess: for an undeclared pair `lookup_by_identifier`
    legitimately returns a LIST, and picking one is the defect this exists to stop.
    """


def is_declared_violation(exc: BaseException) -> bool:
    """Is this a unique violation of a DECLARATION index (not some other constraint)?"""
    import asyncpg as _asyncpg
    return (isinstance(exc, _asyncpg.UniqueViolationError)
            and str(getattr(exc, 'constraint_name', '') or '').startswith(DECLARED_INDEX_PREFIX))


async def holder_of(conn, namespace: str, value: str, entity_type_id: Optional[int]) -> Optional[str]:
    """The entity holding an ACTIVE declared identifier."""
    return await conn.fetchval(
        "SELECT entity_id FROM entity_identifier WHERE identifier_namespace = $1 "
        "AND identifier_value = $2 AND entity_type_id IS NOT DISTINCT FROM $3 "
        f"AND status = '{ACTIVE}' LIMIT 1",
        namespace, value, entity_type_id)


class IdentifierMixin:
    """Identifier CRUD methods."""

    pool: asyncpg.Pool

    async def _log_change(self, conn: asyncpg.Connection, entity_id: str,
                          change_type: str, details: Dict[str, Any],
                          changed_by: Optional[str] = None) -> None: ...

    async def get_entity(self, entity_id: str) -> Optional[Dict[str, Any]]: ...

    async def get_entities(self, entity_ids: List[str]) -> List[Dict[str, Any]]: ...

    async def _insert_identifier(
        self, conn, entity_id: str,
        identifier_namespace: str, identifier_value: str,
        is_primary: bool = False, created_by: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert a NEW entity's identifier within the caller's transaction.

        For `create_entity`: the entity was just created, so it holds nothing
        and the only possible same-entity duplicate is a value listed twice in
        the request, which `_insert_entity_rows` dedupes before calling this.
        """
        validate_identifier_input(identifier_namespace, identifier_value)
        row = await self._insert_identifier_row(
            conn, entity_id, identifier_namespace, identifier_value,
            is_primary, created_by, notes)
        await self._log_change(conn, entity_id, 'identifier_added', {
            'namespace': identifier_namespace, 'value': identifier_value
        }, changed_by=created_by)
        return row

    async def _insert_identifier_row(
        self, conn, entity_id: str, identifier_namespace: str, identifier_value: str,
        is_primary: bool = False, created_by: Optional[str] = None,
        notes: Optional[str] = None, *, on_conflict_do_nothing: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """The INSERT itself. With `on_conflict_do_nothing`, None when the entity holds it.

        `on_conflict_do_nothing` requires the per-entity index to be VALID, and
        names it as the arbiter: a bare `DO NOTHING` would also swallow a
        declared index's violation and hide a claim by another entity.
        """
        # Auto-register the namespace in identifier_type on first use, preserving
        # the old free-text "new type appears by being used" behavior now that a
        # managed table exists. Idempotent; label defaults to the key.
        await conn.execute(
            "INSERT INTO identifier_type (type_key, type_label) VALUES ($1, $1) "
            "ON CONFLICT (type_key) DO NOTHING",
            identifier_namespace
        )
        # The entity's TYPE goes on the row (`issues/227`), so a declaration —
        # a partial unique index on (namespace, value, entity_type_id) — covers
        # it. A declared value held by another entity fails HERE, for every
        # write path; the callers turn that into `IdentifierClaimed`.
        conflict = (" ON CONFLICT (entity_id, identifier_namespace, identifier_value) "
                    f"WHERE status = '{ACTIVE}' DO NOTHING" if on_conflict_do_nothing else "")
        row = await conn.fetchrow(
            "INSERT INTO entity_identifier (entity_id, identifier_namespace, identifier_value, "
            "is_primary, created_by, notes, entity_type_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, "
            "(SELECT entity_type_id FROM entity WHERE entity_id = $1::varchar))"
            f"{conflict} RETURNING *",
            entity_id, identifier_namespace, identifier_value, is_primary, created_by, notes
        )
        return dict(row) if row else None

    async def add_identifier(
        self, entity_id: str,
        identifier_namespace: str, identifier_value: str,
        is_primary: bool = False, created_by: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add an external identifier to an entity. Idempotent (G2).

        Returns the new row. Raises:
            IdentifierAlreadyHeld: the entity already holds this active value;
                carries the existing row. Nothing is written.
            IdentifierClaimed: the pair is DECLARED unique and ANOTHER entity
                holds the value (`issues/227`).
            IdentifierStoreFailed: the conflicting row vanished twice (retryable).
            ValueError: unknown entity, or a namespace / value the table can't hold.
        """
        validate_identifier_input(identifier_namespace, identifier_value)
        async with self.pool.acquire() as conn:
            index_valid = await per_entity_index_valid(conn)
            return await self._add_identifier_on(
                conn, entity_id, identifier_namespace, identifier_value,
                is_primary, created_by, notes, index_valid=index_valid)

    async def _add_identifier_on(
        self, conn, entity_id: str, identifier_namespace: str, identifier_value: str,
        is_primary: bool = False, created_by: Optional[str] = None,
        notes: Optional[str] = None, *, index_valid: bool,
        reject_deleted: bool = False,
    ) -> Dict[str, Any]:
        """One idempotent add on `conn`, in its own transaction(s). See `add_identifier`.

        "Already held" — found by the serialized check, by `DO NOTHING`, by a
        unique violation of the per-entity index (building / invalid), or by a
        declared index whose holder is this entity — is answered by reading the
        existing row back. If that row was retracted in between, the add is
        retried once; a second miss is `IdentifierStoreFailed`.
        """
        for _attempt in range(2):
            row = await self._try_add(
                conn, entity_id, identifier_namespace, identifier_value,
                is_primary, created_by, notes, index_valid=index_valid,
                reject_deleted=reject_deleted)
            if row is not None:
                return row
            existing = await self._active_identifier(
                conn, entity_id, identifier_namespace, identifier_value)
            if existing is not None:
                raise IdentifierAlreadyHeld(existing)
        raise IdentifierStoreFailed(
            f"{identifier_namespace} {identifier_value!r} on {entity_id}: the conflicting row "
            f"was retracted while the add ran, twice; nothing was written, retry")

    async def _active_identifier(self, conn, entity_id: str, namespace: str,
                                 value: str) -> Optional[Dict[str, Any]]:
        """The entity's earliest active row for (namespace, value), if any."""
        row = await conn.fetchrow(
            "SELECT * FROM entity_identifier WHERE entity_id = $1 AND identifier_namespace = $2 "
            f"AND identifier_value = $3 AND status = '{ACTIVE}' ORDER BY identifier_id LIMIT 1",
            entity_id, namespace, value)
        return dict(row) if row else None

    async def _try_add(
        self, conn, entity_id: str, namespace: str, value: str,
        is_primary: bool, created_by: Optional[str], notes: Optional[str], *,
        index_valid: bool, reject_deleted: bool,
    ) -> Optional[Dict[str, Any]]:
        """Insert in one transaction. The new row, or None when the entity already holds it."""
        type_id = None
        try:
            async with conn.transaction():
                ent = await conn.fetchrow(
                    "SELECT entity_type_id, status FROM entity WHERE entity_id = $1", entity_id)
                if ent is None:
                    raise IdentifierInputInvalid(f"Entity not found: {entity_id}")
                if reject_deleted and ent['status'] == DELETED:
                    raise IdentifierInputInvalid(f"Entity is deleted: {entity_id}")
                type_id = ent['entity_type_id']
                if index_valid:
                    row = await self._insert_identifier_row(
                        conn, entity_id, namespace, value, is_primary, created_by, notes,
                        on_conflict_do_nothing=True)
                else:
                    # No valid index to arbitrate: serialize adds of this triple,
                    # so two can't both see nothing and both insert.
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
                        f"{entity_id}\x1f{namespace}\x1f{value}", _ADD_LOCK_SEED)
                    if await self._active_identifier(conn, entity_id, namespace, value):
                        return None
                    row = await self._insert_identifier_row(
                        conn, entity_id, namespace, value, is_primary, created_by, notes)
                if row is None:
                    return None
                await self._log_change(conn, entity_id, 'identifier_added', {
                    'namespace': namespace, 'value': value
                }, changed_by=created_by)
                return row
        except Exception as e:
            if is_per_entity_violation(e):
                return None          # building / invalid index caught a non-API writer's row
            if not is_declared_violation(e):
                raise
            # The transaction is rolled back; read who holds it.
            holder = await holder_of(conn, namespace, value, type_id)
            if holder == entity_id:
                return None
            raise IdentifierClaimed(namespace, value, holder) from None

    async def retract_identifier(self, identifier_id: int,
                                retracted_by: Optional[str] = None) -> bool:
        """Retract an identifier (soft-remove)."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"UPDATE entity_identifier SET status = '{RETRACTED}' "
                    f"WHERE identifier_id = $1 AND status != '{RETRACTED}' "
                    "RETURNING entity_id, identifier_namespace, identifier_value",
                    identifier_id
                )
                if row is None:
                    return False

                await self._log_change(conn, row['entity_id'], 'identifier_retracted', {
                    'identifier_id': identifier_id,
                    'namespace': row['identifier_namespace'],
                    'value': row['identifier_value'],
                }, changed_by=retracted_by)
                return True

    async def list_identifiers(self, entity_id: str) -> List[Dict[str, Any]]:
        """List all active identifiers for an entity."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM entity_identifier WHERE entity_id = $1 AND status != '{RETRACTED}' "
                "ORDER BY identifier_namespace, identifier_id",
                entity_id
            )
            return [dict(r) for r in rows]

    async def lookup_by_identifier(
        self, namespace: str, value: str
    ) -> List[Dict[str, Any]]:
        """Find entities by external identifier (namespace + value).

        Returns a list since identifiers are not necessarily unique across entities,
        in `entity_id` order (G9: deterministic, carries no meaning — pick a holder
        by `type_key` / `status`, not by position).
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT ei.entity_id FROM entity_identifier ei "
                "JOIN entity e ON ei.entity_id = e.entity_id "
                "WHERE ei.identifier_namespace = $1 AND ei.identifier_value = $2 "
                f"AND ei.status = '{ACTIVE}' AND e.status != '{DELETED}' "
                "ORDER BY ei.entity_id",
                namespace, value
            )
        return await self.get_entities([r['entity_id'] for r in rows])

    async def lookup_by_identifier_value(self, value: str) -> List[Dict[str, Any]]:
        """Find entities by identifier value across all namespaces, in `entity_id` order."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT ei.entity_id FROM entity_identifier ei "
                "JOIN entity e ON ei.entity_id = e.entity_id "
                "WHERE ei.identifier_value = $1 "
                f"AND ei.status = '{ACTIVE}' AND e.status != '{DELETED}' "
                "ORDER BY ei.entity_id",
                value
            )
        return await self.get_entities([r['entity_id'] for r in rows])
