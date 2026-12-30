"""The trigram index's pending list: a larger limit, cleaned by maintenance.

Write-performance plan P1.2 T1. Every space's term table carries one GIN
trigram index (`idx_*_term_trgm`, `gin_trgm_ops`) for the text filters. GIN
indexes take new entries into a PENDING LIST first and merge it into the main
tree when the list passes `gin_pending_list_limit`, and the merge runs inside
whichever INSERT crossed the limit. At the server default of 4 MB that is most
large writes: one decision-shaped write adds ~420 pending pages (~3.3 MB), so
the flush landed on four writes in five.

Measured on a 14.4M-quad space (scratch EC2 stack, cold, 6 runs per arm):

  * the flush costs the write that triggers it ~1.0 s (term insert 0.09 s
    without it, 1.07 s with it);
  * with the limit raised and the list cleaned beforehand, no write flushed;
  * cleaning is nearly flat in the amount pending, because the cost is reading
    the cold main-tree leaves and a batch of writes shares them: 1.1 s cold for
    one write's entries, 1.2 s for 4, 1.3 s for 8, 1.6 s for 16;
  * a trigram search reads the whole pending list: ~5,000 pending pages took a
    search from 26 to 42 ms.

So: a larger per-index limit (`LIMIT_KB`, 32 MB by default, about ten large
writes) and `gin_clean_pending_list()` from the maintenance cycle, which merges
the list off the write path. A write that fills the list before maintenance
gets to it still flushes, but that is one flush for ~10 writes' entries at a
cost close to one write's. The search cost stays bounded by the limit.

New spaces get the limit in their CREATE INDEX (`sparql_sql_schema`); existing
spaces get it from `scripts/migrate_trgm_pending_list_limit.py`, and the
maintenance cycle reports a space without it.

The index covers literal terms only (`INDEX_PREDICATE`, `issues/383`); existing
spaces are converted by `scripts/migrate_trgm_literal_only.py`.
"""

import logging
import os
from typing import Optional

from .space_names import space_prefix

logger = logging.getLogger(__name__)

# gin_pending_list_limit is in kB. 0 leaves the index on the server default.
LIMIT_KB = int(os.environ.get("VG_TRGM_PENDING_LIST_LIMIT_KB", "32768"))


# LITERAL TERMS ONLY (`issues/383`). The index used to cover every term's text,
# and on a large space ~98% of that text is URIs: a 1% sample of a 13.9M-term
# table was 95% URIs by count and 98% by bytes. Text search targets literal
# values. A non-STR CONTAINS / STRSTARTS / STRENDS / REGEX already matches
# literals only, and `filter_pushdown` emits exactly `term_type = 'L' AND (...)`,
# which implies this predicate, so the planner uses the partial index. A STR()
# search, which also covers URI text, is no longer pushed down
# (`text_needle.is_servable`).
INDEX_PREDICATE = "term_type = 'L'"


def trgm_index_name(space_id: str) -> str:
    return f"idx_{space_prefix(space_id)}_term_trgm"


def index_definition_sql(space_id: str, term_table: str, name: str = None,
                         concurrently: bool = False) -> str:
    """The trigram index's CREATE INDEX, as new spaces get it and the migration builds it."""
    return (f"CREATE INDEX {'CONCURRENTLY ' if concurrently else ''}IF NOT EXISTS "
            f"{name or trgm_index_name(space_id)} ON {term_table} "
            f"USING gin (term_text gin_trgm_ops){index_options_sql()} "
            f"WHERE {INDEX_PREDICATE}")


def index_options_sql() -> str:
    """The WITH clause for the trigram index's CREATE INDEX ('' when unset)."""
    return f" WITH (gin_pending_list_limit = {LIMIT_KB})" if LIMIT_KB > 0 else ""


def is_literal_only(indexdef: str) -> bool:
    """Does this index definition (`pg_get_indexdef`) carry `INDEX_PREDICATE`?

    PostgreSQL prints it back as `WHERE (term_type = 'L'::bpchar)`.
    """
    d = (indexdef or "").lower().replace('"', "")
    if " where " not in d:
        return False
    tail = d.split(" where ", 1)[1].replace("::bpchar", "").replace("(", "").replace(")", "")
    return tail.strip() == "term_type = 'l'"


async def index_is_literal_only(conn, space_id: str) -> Optional[bool]:
    """Whether the space's trigram index is the literal-only one; None if it has none."""
    d = await conn.fetchval(
        "SELECT pg_get_indexdef(c.oid) FROM pg_class c JOIN pg_namespace n "
        "ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relname = $1",
        trgm_index_name(space_id))
    return None if d is None else is_literal_only(d)


async def pending_limit_kb(conn, space_id: str) -> Optional[int]:
    """The index's own gin_pending_list_limit, or None (server default / no index)."""
    opts = await conn.fetchval(
        "SELECT c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = $1", trgm_index_name(space_id))
    for opt in opts or []:
        key, _, value = opt.partition("=")
        if key == "gin_pending_list_limit":
            return int(value)
    return None


async def clean_pending_list(conn, space_id: str) -> Optional[int]:
    """Merge the trigram index's pending list. Returns pages cleaned, None if no index.

    Concurrent writes are not blocked: an insert that crosses the limit while
    this runs skips its own cleanup instead of waiting for this one.
    """
    name = trgm_index_name(space_id)
    if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{name}"):
        return None
    return await conn.fetchval("SELECT gin_clean_pending_list($1::regclass)", f"public.{name}")
