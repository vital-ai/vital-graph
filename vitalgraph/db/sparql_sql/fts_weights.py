"""FTS field weighting: per-property weights A-D in one stored tsvector.

WHY. An FTS index's text is the mapped properties joined into one string, and
`to_tsvector` gives every lexeme the same (default, D) weight. So `ts_rank_cd`
cannot tell a name match from a description match. Searching KG types for
"certain" ranked types whose descriptions say "certain" several times above
`Certainty`, the type whose NAME matches.

HOW. A search-mapping property may carry a weight, `A` (highest) to `D`
(lowest, and the default). When the rule for a subject weights anything above
D, the populator also writes `search_text_weighted`, a 4-element text array
holding the property values for A, B, C and D (plus a fingerprint, below).
The tsv trigger then builds

    setweight(<tsvector of [1]>, 'A') || setweight(<[2]>, 'B')
 || setweight(<[3]>, 'C') || setweight(<[4]>, 'D')

instead of the tsvector of `search_text`. `search_text` keeps the full text in
mapping order: it is what is displayed, and what a vector index embeds.

`ts_rank_cd`'s default weights are {D 0.1, C 0.2, B 0.4, A 1.0}, so an A
lexeme counts 10x a D one. Match semantics do not change: `tsv @@ q` ignores
weights, so weighting reorders results and never adds or removes one.

THE WEIGHTED TEXTS ARE TIED TO THE SEARCH TEXT. Writers append a fifth
element, a fingerprint of the `search_text` stored with them (`stamped_sql`,
computed in SQL from the stored value). The weighted tsvector is used only
while that fingerprint matches the row's current `search_text`; otherwise the
row is indexed from `search_text` as before. So a writer that updates
`search_text` alone (an older server after a rollback, a manual UPDATE) cannot
leave the row ranked by stale weighted texts: the trigger fires on
`search_text`, the fingerprint no longer matches, and the tsvector is rebuilt
from the current text.

UNWEIGHTED INDEXES ARE UNCHANGED. With `search_text_weighted` NULL, which it
is for every row whose rule has no weight above D, the trigger computes
exactly the expression it always has.

HYBRID SEARCH IS UNWEIGHTED ON PURPOSE. Its lexical arm passes
`EQUAL_RANK_WEIGHTS` to `ts_rank_cd`, which scores a weighted tsvector exactly
as the unweighted one scored. Hybrid KG-type search's 0.15 name-match bonus
(`kg_impl/kgtype_name_match.py`) was tuned against that arm, and weighting it
would double-count the name.

INSTALLS THAT HAVE NOT MIGRATED. Older FTS tables have no
`search_text_weighted` column, and older `search_mapping_property` tables no
`weight`. The SQL builders take `weighted=False` for those, and
`has_column` lets callers find out. Writers then index unweighted and log
that `migrate_fts_field_weights` has not been run. A trigger body must never
name a column its table lacks: PL/pgSQL resolves `NEW.x` when the trigger
fires, so every write would fail.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: tsvector weight labels, highest first. Their order is the array order of
#: `search_text_weighted`.
WEIGHT_CLASSES: Tuple[str, ...] = ("A", "B", "C", "D")

#: The weight of a property with none set: PostgreSQL's own default label.
DEFAULT_WEIGHT = "D"

#: The column on each `{space}_fts_{index}` table.
WEIGHTED_COLUMN = "search_text_weighted"

#: 1-based array position of the `search_text` fingerprint, after the four
#: weight classes.
FINGERPRINT_INDEX = len(WEIGHT_CLASSES) + 1


def fingerprint_sql(text_sql: str) -> str:
    """SQL for the fingerprint of a search text: hex SHA-256 of its UTF-8
    bytes. sha256 rather than md5, which a FIPS-mode server refuses."""
    return f"encode(sha256(convert_to(COALESCE({text_sql}, ''), 'UTF8')), 'hex')"


def stamped_sql(array_sql: str, text_sql: str) -> str:
    """SQL for the value to store in `search_text_weighted`: the four weighted
    texts plus the fingerprint of `text_sql`, or NULL for an unweighted row.
    Writers pass the same parameter as the `search_text` they store, so the
    fingerprint is of exactly the stored value."""
    return (f"CASE WHEN {array_sql} IS NULL THEN NULL "
            f"ELSE {array_sql} || {fingerprint_sql(text_sql)} END")

#: The column on each `{space}_search_mapping_property` table.
WEIGHT_COLUMN = "weight"

#: `ts_rank_cd(weights, ...)` that scores every label as D (0.1). This is what
#: an unweighted tsvector scored, so a weighted tsvector ranked with it gives
#: the old score. Order is {D, C, B, A}, as PostgreSQL defines it.
EQUAL_RANK_WEIGHTS = "'{0.1,0.1,0.1,0.1}'::float4[]"


class InvalidFtsWeight(ValueError):
    """A weight that is not one of A, B, C, D (a domain outcome, not a fault)."""


class FtsWeightsNotMigrated(RuntimeError):
    """A weight was set on a database that has not run the migration.

    A domain outcome too: the request is refused with a message naming the
    step, rather than half-applied.
    """


def normalize_weight(weight: Optional[str]) -> Optional[str]:
    """`weight` upper-cased if valid, None when unset; else raise.

    None and '' both mean "no weight set", which ranks as D.
    """
    if weight is None or weight == "":
        return None
    if not isinstance(weight, str) or weight.strip().upper() not in WEIGHT_CLASSES:
        raise InvalidFtsWeight(
            f"invalid FTS weight {weight!r}: expected one of A, B, C, D")
    return weight.strip().upper()


def is_weighted(weights: Optional[Dict[str, str]]) -> bool:
    """True when any property is weighted above D, i.e. weighting changes ranks.

    All-D (or no weights) is the unweighted index: every lexeme is D either
    way, so the stored tsvector would be identical and is not written weighted.
    """
    return bool(weights) and any(w != DEFAULT_WEIGHT for w in weights.values())


def tsv_expr(languages: Optional[Sequence[str]], row: str = "",
             weighted: bool = True, joiner: str = " || ") -> str:
    """The tsvector of one FTS row, weighted when the row carries weights.

    `row` prefixes the column names: `NEW.` in the trigger, `t.` in a joined
    UPDATE, '' for a plain UPDATE.

    `weighted=False` gives the old expression byte for byte, for a table that
    has no `search_text_weighted` column (see the module docstring).

    Weighted, the row's weighted texts are used only while their fingerprint
    matches its `search_text` (see the module docstring); CASE evaluates in
    order, so an unweighted row never computes the hash.
    """
    from .fts_languages import tsvector_expr
    plain = tsvector_expr(languages, f"COALESCE({row}search_text, '')",
                          joiner=joiner)
    if not weighted:
        return plain
    col = f"{row}{WEIGHTED_COLUMN}"
    arms = []
    for i, w in enumerate(WEIGHT_CLASSES, start=1):
        text_sql = "COALESCE(%s[%d], '')" % (col, i)
        arms.append(f"setweight({tsvector_expr(languages, text_sql)}, '{w}')")
    fingerprint = fingerprint_sql(f"{row}search_text")
    return (f"CASE WHEN {col} IS NULL THEN {plain}\n"
            f"         WHEN {col}[{FINGERPRINT_INDEX}] IS DISTINCT FROM {fingerprint}"
            f" THEN {plain}\n"
            f"         ELSE " + "\n           || ".join(arms) + " END")


# ---------------------------------------------------------------------------
# Column presence, for installs that have not run the migration
# ---------------------------------------------------------------------------

# table -> (present, checked_at). A present column stays present, so True is
# cached for good; False is re-checked after `_ABSENT_TTL` seconds so the
# migration takes effect without a restart.
_column_cache: Dict[Tuple[str, str], Tuple[bool, float]] = {}
_ABSENT_TTL = 300.0
_warned: set = set()


async def has_column(conn, table: str, column: str) -> bool:
    """Whether `table` has `column`. A catalog read, cached (see above).

    A catalog read rather than try/except on the real statement: a failed
    statement aborts the caller's transaction, and auto-sync writes FTS rows
    inside the data write's transaction.
    """
    key = (table, column)
    hit = _column_cache.get(key)
    now = time.monotonic()
    if hit is not None and (hit[0] or now - hit[1] < _ABSENT_TTL):
        return hit[0]
    present = bool(await conn.fetchval(
        "SELECT 1 FROM pg_attribute "
        "WHERE attrelid = to_regclass($1) AND attname = $2 "
        "AND NOT attisdropped AND attnum > 0", table, column))
    _column_cache[key] = (present, now)
    return present


def warn_unmigrated(table: str, column: str) -> None:
    """Log once per table that weighting is configured but cannot be stored."""
    if (table, column) in _warned:
        return
    _warned.add((table, column))
    logger.warning(
        "%s has no %s column, so FTS field weights are ignored for it; run "
        "python -m vitalgraph.db.migrations.migrate_fts_field_weights --apply "
        "on this database", table, column)


def split_weighted(parts: List[Tuple[str, str]], separator: str) -> List[str]:
    """[(weight, text)] -> the 4 texts for A, B, C, D, each joined by `separator`.

    An empty class is '' (not NULL), so the array is always 4 elements.
    """
    buckets: Dict[str, List[str]] = {w: [] for w in WEIGHT_CLASSES}
    for weight, text in parts:
        buckets[weight if weight in buckets else DEFAULT_WEIGHT].append(text)
    return [separator.join(buckets[w]) for w in WEIGHT_CLASSES]
