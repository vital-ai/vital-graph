"""Bulk-load strategies for the term and rdf_quad tables.

The right strategy depends on load *context*, not batch size alone:

- ``insert_terms_quads_executemany`` — asyncpg pipelines the parameter sets;
  PostgreSQL maintains every index incrementally as it inserts.  This is the
  right choice for incremental writes into a **served** table: it touches only
  the new rows' index entries (cost ∝ batch size, not table size) and never
  disrupts concurrent readers.

- ``bulk_load_with_index_rebuild`` — drop the secondary indexes, COPY the rows
  in via staging temp tables (``INSERT … SELECT … ON CONFLICT``), then rebuild
  the indexes once with a bulk sort-merge build.  COPY moves data ~6× faster
  than executemany and the one-shot index build beats N random index writes —
  but the rebuild cost is ∝ the **whole table**, and dropping indexes disrupts
  reads, so this is only for loading into an **empty** space (or an explicit
  maintenance window).  Loading a small batch into a huge existing table this
  way would rebuild billions of rows to add thousands — the opposite of a win.

``insert_terms_quads_copy`` (COPY + staging, indexes left in place) is the
building block the rebuild path reuses once the secondary indexes are gone.

- ``insert_terms_quads_unnest`` — the same incremental, index-live write as
  executemany, but ONE ``INSERT … SELECT FROM unnest(arrays)`` per table
  instead of one statement per row. For a batch of thousands of rows into a
  served table this is the right choice (issues/271): the executor starts once,
  not 8,500 times, and the rows go in sorted by primary key, so consecutive rows
  land on neighbouring leaf pages of the subject-leading indexes. Arrays rather
  than COPY-to-staging, because a temp table per write churns the system
  catalogs at the rate the UW decision writes arrive.
"""

from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional, Sequence, Set, Tuple
import uuid

logger = logging.getLogger(__name__)

# Below this many quads the COPY/rebuild fixed overhead (temp tables, index
# build startup) costs more than it saves — use executemany.
REBUILD_MIN_QUADS = 10_000

# At or above this many rows (terms + quads) an incremental write goes in as one
# INSERT .. SELECT FROM unnest(...) per table (issues/271). Below it the batch is
# a handful of statements and executemany's pipelining is as good.
UNNEST_MIN_ROWS = int(os.getenv("VG_UNNEST_MIN_ROWS", "500"))

_TERM_COLS = ("term_uuid", "term_text", "term_type", "lang", "datatype_id")
_QUAD_COLS = ("subject_uuid", "predicate_uuid", "object_uuid", "context_uuid")


async def _insert_terms_unnest(conn, t: Dict[str, str], term_args: List[Tuple],
                               new_terms_out: Optional[Set[uuid.UUID]]) -> None:
    """One ordered `INSERT … SELECT FROM unnest` for the terms.

    With `new_terms_out`, the statement RETURNs the terms it actually inserted
    and adds their uuids to the set. `ON CONFLICT DO NOTHING … RETURNING`
    returns only inserted rows, so a uuid lands in the set exactly when this
    write created the term. That is what tells the derived-table syncs a
    subject is NEW TO THE SPACE (`uw_write_random_key_locality_plan.md` P1.1):
    every writer stores a quad's terms before the quad, and terms are never
    garbage-collected, so a uuid with no term row is referenced by no quad and
    no edge row. A term another transaction inserted concurrently is waited
    for and then counts as a conflict, so it is never reported new here.
    """
    u, text, ttype, lang, dt = (list(c) for c in zip(*term_args))
    sql = (f"INSERT INTO {t['term']} ({', '.join(_TERM_COLS)}) "
           f"SELECT * FROM unnest($1::uuid[], $2::text[], $3::text[], "
           f"$4::text[], $5::bigint[]) "
           f"ORDER BY 1 ON CONFLICT DO NOTHING")
    if new_terms_out is None:
        await conn.execute(sql, u, text, ttype, lang, dt)
        return
    rows = await conn.fetch(sql + " RETURNING term_uuid", u, text, ttype, lang, dt)
    new_terms_out.update(r["term_uuid"] for r in rows)


async def insert_terms_quads_executemany(
    conn,
    t: Dict[str, str],
    term_args: List[Tuple],
    quad_rows: List[Tuple],
    new_terms_out: Optional[Set[uuid.UUID]] = None,
) -> int:
    """Insert terms and quads via executemany (ON CONFLICT DO NOTHING).

    With `new_terms_out`, the terms go in as one unnest statement instead, so
    the write learns which terms it created (see `_insert_terms_unnest`);
    executemany cannot return rows.
    """
    if new_terms_out is not None:
        if term_args:
            await _insert_terms_unnest(conn, t, term_args, new_terms_out)
    else:
        await conn.executemany(
            f"INSERT INTO {t['term']} ({', '.join(_TERM_COLS)}) "
            f"VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
            term_args,
        )
    await conn.executemany(
        f"INSERT INTO {t['rdf_quad']} ({', '.join(_QUAD_COLS)}) "
        f"VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
        quad_rows,
    )
    return len(quad_rows)


async def insert_terms_quads_unnest(
    conn,
    t: Dict[str, str],
    term_args: List[Tuple],
    quad_rows: List[Tuple],
    new_terms_out: Optional[Set[uuid.UUID]] = None,
) -> int:
    """Insert terms and quads as one set-based statement per table.

    Same result as `insert_terms_quads_executemany` — ON CONFLICT DO NOTHING
    against stored rows, and against duplicates within the batch, which DO
    NOTHING settles inside one statement as well — but one executor run per
    table instead of one per row.

    ORDERED BY THE PRIMARY KEY. Every writer then takes the term and quad keys
    in the same global order, which can only remove lock-order deadlocks
    between concurrent batches (issues/115, 152), and successive rows fall on
    neighbouring leaves of the pkey and the other subject-leading indexes.
    """
    if term_args:
        await _insert_terms_unnest(conn, t, term_args, new_terms_out)
    if quad_rows:
        s, p, o, g = (list(c) for c in zip(*quad_rows))
        await conn.execute(
            f"INSERT INTO {t['rdf_quad']} ({', '.join(_QUAD_COLS)}) "
            f"SELECT * FROM unnest($1::uuid[], $2::uuid[], $3::uuid[], $4::uuid[]) "
            f"ORDER BY 1, 2, 3, 4 ON CONFLICT DO NOTHING",
            s, p, o, g)
    return len(quad_rows)


async def insert_terms_quads_copy(
    conn,
    t: Dict[str, str],
    term_args: List[Tuple],
    quad_rows: List[Tuple],
    terms_direct: bool = False,
) -> int:
    """Insert terms and quads via COPY.

    - Quads carry a random ``quad_uuid`` default in their PK, so an insert can
      never conflict (matching the executemany path, where ON CONFLICT is a
      no-op for quads).  Quads always COPY **directly** — no staging.
    - Terms have a deterministic PK (term_uuid), so a term already in the table
      would collide.  When the term table is empty (``terms_direct=True``, a
      fresh-space load) and the caller's ``term_args`` are pre-deduped, terms
      also COPY directly.  Otherwise COPY into an ``ON COMMIT DROP`` staging
      table then ``INSERT … SELECT … ON CONFLICT DO NOTHING`` to dedup against
      existing rows.

    Requires an open transaction when staging (``ON COMMIT DROP``).
    """
    term_table = t['term'].split('.')[-1]
    if terms_direct:
        await conn.copy_records_to_table(
            term_table, records=term_args, columns=list(_TERM_COLS))
    else:
        stage_term = f"_stage_term_{uuid.uuid4().hex[:12]}"
        await conn.execute(
            f"CREATE TEMP TABLE {stage_term} "
            f"(term_uuid uuid, term_text text, term_type char(1), "
            f"lang text, datatype_id int) ON COMMIT DROP")
        await conn.copy_records_to_table(stage_term, records=term_args)
        await conn.execute(
            f"INSERT INTO {t['term']} ({', '.join(_TERM_COLS)}) "
            f"SELECT {', '.join(_TERM_COLS)} FROM {stage_term} "
            f"ON CONFLICT DO NOTHING")

    quad_table = t['rdf_quad'].split('.')[-1]
    await conn.copy_records_to_table(
        quad_table, records=quad_rows, columns=list(_QUAD_COLS))

    return len(quad_rows)


async def bulk_load_with_index_rebuild(
    conn,
    t: Dict[str, str],
    term_args: List[Tuple],
    quad_rows: List[Tuple],
    drop_index_sql: Sequence[str],
    create_index_sql: Sequence[str],
    terms_direct: bool = False,
) -> int:
    """Drop secondary indexes → COPY the rows in → rebuild the indexes once.

    Caller must ensure this is safe: the target space is empty or in a
    maintenance window (dropping indexes disrupts concurrent reads, and the
    rebuild cost is proportional to the whole table).  The 5-col PK is a table
    constraint (not in drop_index_sql), so it stays for the COPY.  Pass
    ``terms_direct=True`` only when the term table is empty.  Runs inside the
    caller's transaction; index DDL is non-CONCURRENT (fine on an empty/idle
    table) so it commits atomically with the load.
    """
    # timeout=None on the DDL: the pool's `command_timeout` is a 60s QUERY
    # fence, and an index build is not a query — 40,983 ms for one index on
    # 50.5M rows, so a larger space crosses it (`issues/079`). Here a timeout
    # would roll the whole load back rather than corrupt anything, since this
    # runs in the caller's transaction, but losing a completed COPY to a fence
    # that was never meant for DDL is still the wrong outcome.
    for stmt in drop_index_sql:
        await conn.execute(stmt, timeout=None)
    await insert_terms_quads_copy(conn, t, term_args, quad_rows,
                                  terms_direct=terms_direct)
    for stmt in create_index_sql:
        await conn.execute(stmt, timeout=None)
    return len(quad_rows)
