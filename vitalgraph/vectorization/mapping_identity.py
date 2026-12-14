"""A search or fuzzy mapping's identity: (index_name, mapping_type, type_uri).

Search-text resolution uses one row per identity (the lowest mapping_id) and
config apply matches on it, so a second row with the same identity is never
meaningful: unreachable for search mappings, a silent extra scope for fuzzy
ones. Creating a mapping whose identity exists therefore returns the existing
row (`created=False`) instead of inserting.

Check-then-insert runs under a per-space, per-table advisory lock, so it holds
on a space that predates the unique index (`sparql_sql_schema.mapping_key_index_sql`);
with the index present a concurrent insert that still slips through raises a
unique violation, which is answered the same way.
"""
from __future__ import annotations

from typing import Optional, Sequence, Tuple


def _find_sql(table: str) -> str:
    return (f"SELECT mapping_id FROM {table} WHERE index_name = $1 AND mapping_type = $2 "
            f"AND type_uri IS NOT DISTINCT FROM $3 ORDER BY mapping_id LIMIT 1")


async def find_mapping_id(conn, table: str, index_name: str, mapping_type: str,
                          type_uri: Optional[str]) -> Optional[int]:
    return await conn.fetchval(_find_sql(table), index_name, mapping_type, type_uri)


async def ensure_mapping(conn, table: str, index_name: str, mapping_type: str,
                         type_uri: Optional[str], insert_sql: str,
                         insert_args: Sequence) -> Tuple[int, bool]:
    """(mapping_id, created). `insert_sql` must RETURN mapping_id."""
    import asyncpg
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"vg:mapping:{table}")
        existing = await find_mapping_id(conn, table, index_name, mapping_type, type_uri)
        if existing is not None:
            return existing, False
        try:
            async with conn.transaction():          # savepoint: a violation leaves the outer usable
                return await conn.fetchval(insert_sql, *insert_args), True
        except asyncpg.UniqueViolationError:
            pass
        return await find_mapping_id(conn, table, index_name, mapping_type, type_uri), False


async def ensure_property(conn, property_table: str, mapping_id: int, property_uri: str,
                          property_role: str, ordinal: int) -> Tuple[int, bool]:
    """(property_id, created): a property already on the mapping is returned as is
    (its role and ordinal unchanged) — the (mapping_id, property_uri) pair is unique."""
    pid = await conn.fetchval(
        f"INSERT INTO {property_table} (mapping_id, property_uri, property_role, ordinal) "
        f"VALUES ($1, $2, $3, $4) ON CONFLICT (mapping_id, property_uri) DO NOTHING "
        f"RETURNING property_id", mapping_id, property_uri, property_role, ordinal)
    if pid is not None:
        return pid, True
    return await conn.fetchval(
        f"SELECT property_id FROM {property_table} WHERE mapping_id = $1 AND property_uri = $2",
        mapping_id, property_uri), False
