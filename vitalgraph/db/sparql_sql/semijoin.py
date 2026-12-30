"""Mark inner JOINs that can be emitted as existence tests (issues/040).

A KGQuery frame criteria compiles to

    SLICE → DISTINCT → PROJECT[?entity] → ORDER → JOIN(A, B)

where A binds ?entity and B is the frame/slot chain: ten more tables binding
nothing the caller asked for. As a JOIN every matching combination crosses it
and `DISTINCT` collapses them afterwards, so a 25-row page costs proportional to
the whole match set. On a 100,000-entity space that is not slow, it is broken —
three of four ordinary lead queries exceed the 30s client timeout.

As `A WHERE EXISTS (B)` each row of A is tested once and kept or dropped.

This pass marks two things, and the second is as important as the first:

  hints['semijoin']          on the JOIN — emit the right side as an existence
                             test rather than a join

This pass used to also mark hints['distinct_redundant'] on the DISTINCT above,
reasoning that EXISTS yields at most one row per outer row so the DISTINCT
removed nothing. That was wrong and is removed (issues/046). EXISTS does not
multiply the outer rows, but it does not deduplicate them either, and the outer
side is not one row per entity whenever the same (s,p,o,c) is stored more than
once — which rdf_quad permits, the rows differing by quad_uuid/dataset. On a
production copy 82 subjects carried the anchor quad twice or more and the result
came back with 34,659 rows for 34,423 entities: the right set, the wrong
multiplicity. Set-membership checks cannot see that, which is how it shipped.

The blocking-node problem the elision was meant to solve is real, and is now
solved where it belongs: emit_slice._emit_two_phase deduplicates on the ORDER BY
key itself, so PostgreSQL emits Unique over an already-ordered scan, which
streams rather than blocks.

WHEN THE REWRITE IS VALID, and every clause matters:

1. **Inner join only.** For a LEFT JOIN the right side must contribute
   bindings, not merely existence.
2. **The right side adds no variable anyone needs above.** Otherwise its values
   are required in the output and existence is not enough.
3. **There is a DISTINCT above.** A join multiplies rows when the right side
   matches more than once; EXISTS does not. Without a DISTINCT collapsing them
   anyway the rewrite silently *changes the row count* — the query still runs
   and still looks reasonable. This is what makes the two forms equivalent
   rather than merely similar. Note what it does NOT license: the DISTINCT is
   required for the rewrite to be sound, so it cannot then be removed as
   redundant (issues/046).
4. **Shared variables exist.** With none the join is a cartesian product.
5. **Neither side is a VALUES table.** Those carry UNDEF and join under
   compatible-mapping rules that EXISTS does not reproduce.

The analysis is a live-variable pass: walk down carrying the variables some
ancestor still needs, and at each JOIN ask whether the right side's private
variables intersect it. It has to see the whole tree, which is why it is a pass
rather than a check inside `emit_join` — a JOIN cannot tell from its own subtree
whether a variable escapes upward through a sibling.
"""

from __future__ import annotations

import logging
from typing import List, Optional, Set

from .ir import (
    PlanV2,
    KIND_BGP,
    KIND_JOIN, KIND_LEFT_JOIN, KIND_UNION, KIND_MINUS, KIND_TABLE,
    KIND_PROJECT, KIND_DISTINCT, KIND_REDUCED, KIND_SLICE, KIND_ORDER,
    KIND_FILTER, KIND_EXTEND, KIND_GROUP,
)
from .var_scope import compute_scope, vars_in_expr

logger = logging.getLogger(__name__)

# Probing costs O(page / selectivity): to fill a 25-row page it walks
# 25/selectivity candidates. Below this fraction the set-based join wins, and
# not by a little — measured on a 10k fixture, a criterion matching 9% of
# entities went to 0.77x the baseline while one matching 0.96% went to 889x.
# The gate is the difference between this rewrite being a win and being a
# catastrophe on exactly the queries that are cheap today.
MIN_SELECTIVITY = 0.05


def _term_uuid(aliases, text: str, ttype: str, *_identity) -> Optional[str]:
    """Resolve a constant to its term uuid via the map the generator built.

    `materialize_constants` fills `resolved_constants[col_name]`, and
    `constants[(text, type)]` gives the col_name — so the uuid is available
    structurally. This replaces regex-parsing it out of the emitted SQL, which
    coupled the lookup to the SQL text and returned None silently whenever
    anything differed.
    """
    # `*_identity` absorbs the lang/datatype a `leaf_terms` value now carries.
    # Callers splat that value straight in, and there are FIVE of them; a
    # two-argument signature made every one a TypeError that generation
    # swallowed, leaving `range_stats` empty. The slot-sort gate then reads the
    # range as unmeasured, declines, and the `entity_slot_sort` narrowing is
    # lost — 4115x buffers on the range comparator, with no error surfaced.
    lang, dt = (_identity + (None, None))[:2]
    col = getattr(aliases, "constants", {}).get((text, ttype, lang, dt))
    if col is None:
        return None
    return getattr(aliases, "resolved_constants", {}).get(col)


def _constant_pairs(bgp):
    """Yield the (predicate, object) constant leaves of one BGP.

    Both terms come back as FULL term identities — the 4-tuple
    (text, type, lang, datatype) that `leaf_terms` records and that `constants`
    has been keyed on since a2b623a. Splat them straight into `_term_uuid`.

    This exists as one function because it was two, inline, and both truncated
    to (text, type). That silently misses every typed literal: `"x"^^xsd:string`
    is recorded with its datatype and was looked up with None. The miss costs
    the gate its whole signal — the selective leaf disappears, `_leaf_rows`
    returns the next smallest RESOLVABLE leaf instead, and both sides come back
    as the anchor's own count. Measured on production: a true 1/76,328 read as
    76,328/76,328 = 1.000 -> probe, and a 2.7 ms lookup became 54,949 ms.

    One shared producer, so a third call site cannot reintroduce it.
    """
    by_alias: dict = {}
    for (alias, col), term in (bgp.leaf_terms or {}).items():
        if col == "predicate_uuid":
            by_alias.setdefault(alias, {})["p"] = term
        elif col == "object_uuid":
            by_alias.setdefault(alias, {})["o"] = term
    for pair in by_alias.values():
        if "p" in pair and "o" in pair:
            yield pair["p"], pair["o"]


def _leaf_rows_detail(node, aliases, *, filter_derived: bool = True):
    """(smallest count, whether that count saturated) for a subtree's leaves.

    The count is the smallest (predicate, object) row count among the subtree's
    constant leaves. The flag says whether THAT leaf's count hit the generator's
    count cap, making it a lower bound rather than a measurement — which matters
    to anyone who divides by it. `aliases.saturated_pairs` records which pairs
    saturated; before this it was populated and never read.

    `filter_derived=False` counts ONLY what the BGP itself binds, excluding the
    range and text measurements below. Those describe FILTERs sitting ABOVE the
    join, which is exactly right for deciding whether to PROBE this subtree and
    exactly wrong for deciding whether to DRIVE from it: `emit_bgp_anchor` emits
    the BGP's constant leaves and not the filter, so a caller that drives on a
    filter-derived count reproduces the row count without the predicate that
    produced it — and returns rows that do not satisfy the criterion.
    See `emit_slice._try_selective_driven`.

    Reads `plan.leaf_terms`, recorded at collect time, rather than parsing the
    generated SQL. The generator already loads these counts for `reorder_bgp`,
    so the selectivity signal costs nothing extra — and it does not depend on
    the planner, whose own estimate for these shapes is `rows=1` against
    thousands actual.
    """
    stats = getattr(aliases, "quad_stats", None)
    if not stats:
        return None, False
    best = None

    # Numeric ranges, matched by predicate. They cannot be found by walking
    # this subtree for FILTERs: the FILTER sits ABOVE the join, while the
    # predicate it constrains lives in the subtree below. Keying on the
    # predicate uuid is what associates the two — without it the range's count
    # is missed entirely and a 0.16%-selective range reads as 100%, which is
    # how a tight threshold came to be probed at 646x the cost.
    range_stats = getattr(aliases, "range_stats", {}) if filter_derived else {}
    if range_stats:
        preds = set()
        for bgp in _bgps(node):
            for (alias, col), term in (bgp.leaf_terms or {}).items():
                if col == "predicate_uuid":
                    u = _term_uuid(aliases, *term)
                    if u:
                        preds.add(u)
        for (p_uuid, _op, _lit), n in range_stats.items():
            if p_uuid in preds and n is not None and (best is None or n < best):
                best = n

    # Text matches, keyed by predicate for the same reason ranges are: the
    # FILTER sits above the join and the predicate it constrains below it.
    # Without this a selective substring reads as unmeasured, and unmeasured
    # means "keep the current plan" — which is the probe-per-candidate walk.
    text_stats = getattr(aliases, "text_stats", {}) if filter_derived else {}
    if text_stats:
        preds = set()
        for bgp in _bgps(node):
            for (alias, col), term in (bgp.leaf_terms or {}).items():
                if col == "predicate_uuid":
                    u = _term_uuid(aliases, *term)
                    if u:
                        preds.add(u)
        for (p_uuid, _cond), n in text_stats.items():
            if p_uuid in preds and n is not None and (best is None or n < best):
                best = n

    saturated_pairs = getattr(aliases, "saturated_pairs", None) or set()
    best_saturated = False
    for bgp in _bgps(node):
        for p_term, o_term in _constant_pairs(bgp):
            p_uuid = _term_uuid(aliases, *p_term)
            o_uuid = _term_uuid(aliases, *o_term)
            if not p_uuid or not o_uuid:
                continue
            n = stats.get((p_uuid, o_uuid))
            if n is None:
                n = getattr(aliases, "extra_quad_stats", {}).get(
                    (p_uuid, o_uuid))
            if n is not None and (best is None or n < best):
                best = n
                # Only the WINNING leaf's saturation matters. A saturated pair
                # that is not the minimum cannot move the minimum, because
                # saturation only ever understates and the smaller leaf is
                # still smaller.
                best_saturated = (p_uuid, o_uuid) in saturated_pairs
    return best, best_saturated


def _leaf_rows(node, aliases, *, filter_derived: bool = True) -> Optional[int]:
    """See `_leaf_rows_detail`. Returns the count only."""
    return _leaf_rows_detail(node, aliases, filter_derived=filter_derived)[0]


def needed_ranges(plan, aliases) -> set:
    """(predicate_uuid, operator, literal) for each RANGE in the plan.

    Numeric and TEMPORAL both. `_try_numeric_filter` records either kind into
    `range_leaves`, and `emit_bgp` looks the count up by that exact
    `(predicate, op, literal)` key — so surfacing only the numeric ones left
    every dateTime range unmeasured, which `emit_bgp` treats as
    "comparison unsafe" and which left the traversal decision with no estimate
    for a criterion where hop-wise measured 37x better (`issues/090`).

    Read from the FILTER nodes directly, NOT from what `filter_pushdown`
    records: that runs during emission, long after this gate has decided. A
    range criterion also binds no constant object, so `needed_pairs` sees
    nothing for it — and left unestimated the gate declines to probe, which is
    the wrong answer for exactly the queries a range makes broad.
    """
    out = set()
    for var, op, lit in _range_exprs(plan):
        # The variable's leaf gives the predicate whose objects the range
        # constrains — that pair is what the count is over.
        for bgp in _bgps(plan):
            hit = object_leaf(bgp, var, aliases)
            p_uuid = hit[1] if hit else None
            if p_uuid:
                out.add((p_uuid, op, lit))
                break
    return out


def _range_exprs(plan):
    """(variable, operator, literal) for each numeric or temporal range in the
    plan's FILTERs, the literal rendered as `_try_numeric_filter` renders it
    (the count is looked up by that exact form)."""
    from .filter_pushdown import (_NUMERIC_OPS, _numeric_literal,
                                  _datetime_literal, _FLIPPED)
    from ..jena_sparql.jena_types import ExprVar, ExprFunction

    for filt in _filters(plan):
        for expr in (filt.filter_exprs or []):
            if not isinstance(expr, ExprFunction):
                continue
            op = _NUMERIC_OPS.get((expr.name or "").lower())
            if op is None or len(expr.args or []) != 2:
                continue
            left, right = expr.args
            if isinstance(left, ExprVar):
                var = left.var
                lit = _numeric_literal(right)
                if lit is None:
                    lit = _datetime_literal(right)
            elif isinstance(right, ExprVar):
                var = right.var
                lit = _numeric_literal(left)
                if lit is None:
                    lit = _datetime_literal(left)
                op = _FLIPPED[op]
            else:
                continue
            if lit is None:
                continue
            yield var, op, lit


# Lexical forms that mean the same boolean. `true`/`1` are two TERMS and one
# VALUE, which is why `_literal_term_key` refuses a boolean outright: a
# push-down matching one form would silently drop rows written as the other.
#
# For STATISTICS that reasoning inverts — both forms can simply be summed, and
# the result is exact. Refusing meant discarding a count `rdf_stats` already
# holds: on the traversal fixture `hasActive` is 13,198 true against 53,648
# false, a 19.7% criterion, reported as "selectivity unknown".
#
# The datatype is NOT optional here. `'1'` and `'0'` also exist in that space as
# xsd:INTEGER terms, so matching lexical form alone would sum boolean-true with
# integer-1.
_XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"
_BOOLEAN_FORMS = {"true": ("true", "1"), "1": ("true", "1"),
                  "false": ("false", "0"), "0": ("false", "0")}


def _stat_keys(node):
    """Every term equal to this value, as (text, term_type, datatype_uri).

    `datatype_uri` empty means "do not constrain the datatype", which is what
    the URI and plain-literal cases have always done.

    Distinct from `_literal_term_key`, deliberately: that one governs PUSH-DOWN,
    where emitting a constraint over one of several equal terms is wrong. This
    governs COUNTING, where summing them is right.
    """
    from .filter_pushdown import _literal_term_key
    from ..jena_sparql.jena_types import LiteralNode

    if isinstance(node, LiteralNode) and (node.datatype or "") == _XSD_BOOLEAN:
        forms = _BOOLEAN_FORMS.get((node.value or "").strip().lower())
        if not forms:
            return None
        return [(f, "L", _XSD_BOOLEAN) for f in forms]

    key = _literal_term_key(node)
    if key is None:
        return None
    return [(key[0], key[1], "")]


def needed_ins(plan, aliases) -> set:
    """(predicate_uuid, ((term_text, term_type), ...), negated) per `?var IN (...)`.

    The third criterion family, and the cheapest to answer: every value is one
    TERM, so the counts are already in `rdf_stats` keyed by (predicate, object)
    and the selectivity is their sum. Measured on the traversal fixture,
    `category IN ('alpha','beta')` is 21,491 + 16,043 = 37,534, which is the
    exact answer.

    It was invisible only because the IN's constants are registered during
    push-down, at emit time, long after this gate runs — so `needed_pairs` sees
    nothing for it and the leaf reads as UNMEASURED, the same way a range did.

    Single-term values only (`_literal_term_key`): a typed numeric is several
    terms and one value, so summing term counts would not answer the question
    asked.
    """
    from .filter_pushdown import _in_operands, _equality_operands
    from ..jena_sparql.jena_types import ExprFunction

    out = set()
    for filt in _filters(plan):
        for expr in (filt.filter_exprs or []):
            if not isinstance(expr, ExprFunction):
                continue
            ops = _in_operands(expr)
            if ops is not None:
                var_name, sql_op, _conds, nodes = ops
                # NOT IN admits the COMPLEMENT of what these values count.
                # Dropping the operator here reported `NOT IN ('theta')` — 99%
                # of frames — as "criterion admits 1%". The caller inverts
                # against the predicate total; this only has to say which it is.
                negated = sql_op == "NOT IN"
            else:
                # An equality is an IN of one value, and it needs the same
                # answer. Only the FILTER form arrives here: a constant written
                # inline in the triple is a leaf term, so `needed_pairs` already
                # counts it. Measured coverage before this: string, boolean and
                # uri were all counted inline and all unmeasured as a FILTER.
                eq = _equality_operands(expr)
                if eq is None:
                    continue
                # `_equality_operands` matches `eq` only, so `!=` never arrives
                # here — it declines further up and stays unmeasured.
                var_name, nodes, negated = eq[0], [eq[1]], False
            # Every term equal to each value. A typed NUMERIC is still
            # declined — "5", "5.0" and "05" are three terms and one value, and
            # the range path owns that — but a boolean expands to both of its
            # lexical forms and is summed, which is exact.
            per_value = [_stat_keys(n) for n in nodes]
            if not per_value or any(k is None for k in per_value):
                continue
            keys = [k for forms in per_value for k in forms]
            # The VALUES, not their uuids. An IN's constants are registered
            # during push-down, at emit time, so nothing here can resolve them
            # yet — asking for the uuid returned None and every IN was reported
            # unmeasured. The caller resolves and sums in one query instead.
            values = tuple(sorted(keys))
            for bgp in _bgps(plan):
                hit = object_leaf(bgp, var_name, aliases)
                p_uuid = hit[1] if hit else None
                if p_uuid:
                    out.add((p_uuid, values, negated))
                    break
    return out


def text_specs_of_filter(node):
    """(var, term_condition) for each pushed LIKE-family text filter ON THIS NODE.

    Per-node and NOT recursive, unlike `needed_texts`, because the caller that
    needs this — `prune_union._required_subtree_is_dead` — is deciding whether a
    filter is REQUIRED, and recursing would cross the OPTIONAL and UNION
    boundaries that decision turns on.

    Built exactly as `needed_texts` builds it. That module states the rule: "the
    gate and the emitter must accept EXACTLY the same expressions", and a third
    caller acting on a condition the gate never measured is the same bug in a
    new place.
    """
    from .filter_pushdown import _text_search_operands, _esc, _like_escape
    from ..jena_sparql.jena_types import ExprFunction
    from .text_needle import is_servable

    for expr in (getattr(node, "filter_exprs", None) or []):
        if not isinstance(expr, ExprFunction):
            continue
        name = (expr.name or "").lower()
        if name not in ("contains", "strstarts", "strends"):
            continue
        ops = _text_search_operands(expr)
        if ops is None:
            continue
        var, _, literal, ci, _flags, _str = ops
        if var is None or literal is None:
            continue
        # An unservable needle (or a STR() search) is never pushed, so it was
        # never measured.
        if not is_servable(name, literal, _str):
            continue
        esc = _esc(_like_escape(literal))
        like = "ILIKE" if ci else "LIKE"
        if name == "contains":
            cond = f"term_text {like} '%{esc}%'"
        elif name == "strstarts":
            cond = f"term_text {like} '{esc}%'"
        else:
            cond = f"term_text {like} '%{esc}'"
        # As `filter_pushdown` emits it: a non-STR text search matches literals
        # only, and that predicate is what lets the planner use the literal-only
        # trigram index (`issues/383`). Without it this count reads every term.
        yield var, f"term_type = 'L' AND ({cond})"


def object_leaf(bgp, var, aliases):
    """(alias, predicate_uuid) of a leaf where `bgp` binds `var` as the OBJECT
    of a bound predicate, or None.

    OBJECT POSITION ONLY (`issues/292`). Every count this feeds -- text needles,
    ranges, IN lists -- is "quads with this predicate whose OBJECT is in the
    set". This took the variable's first position and ignored its column, so
    `?s <p> ?o FILTER(STRSTARTS(STR(?s), ...))` measured the needle against
    `<p>`'s objects: zero, and `_required_text_matches_nothing` declared the
    query empty. A subject-position variable is simply not measured here.
    """
    slot = (getattr(bgp, "var_slots", None) or {}).get(var)
    if not slot or not slot.positions:
        return None
    leaf_terms = getattr(bgp, "leaf_terms", None) or {}
    for alias, col in slot.positions:
        if col != "object_uuid":
            continue
        pred = leaf_terms.get((alias, "predicate_uuid"))
        if not pred:
            continue
        p_uuid = _term_uuid(aliases, *pred)
        if p_uuid:
            return (alias, p_uuid)
    return None


def text_bgp_binding(bgp, var, aliases):
    """(alias, predicate_uuid) where `bgp` binds `var` as an object -- see
    `object_leaf`."""
    return object_leaf(bgp, var, aliases)


def needed_texts(plan, aliases) -> set:
    """(predicate_uuid, term_condition) for each LIKE-family text match.

    The same problem `needed_ranges` solves, for the same reason: a text match
    binds no constant object, so `needed_pairs` sees nothing for it and the leaf
    reads as UNMEASURED. For a range that meant the gate declined to probe. For
    a text leaf it means nothing can tell a substring matching 2.6M terms from
    one matching none — and those two want opposite plans.

    The count this feeds is served by the GIN trigram index, which is the whole
    point: it is cheap precisely when the answer matters most (`issues/070`).

    LIKE family only. `regex` is deliberately excluded — pg_trgm can serve some
    regexes, but which ones depends on the pattern, and a count that silently
    falls back to a sequential scan would cost more than the plan it informs.
    """
    from .filter_pushdown import _text_search_operands, _esc, _like_escape
    from ..jena_sparql.jena_types import ExprFunction

    out = set()
    for filt in _filters(plan):
        for expr in (filt.filter_exprs or []):
            if not isinstance(expr, ExprFunction):
                continue
            name = (expr.name or "").lower()
            if name not in ("contains", "strstarts", "strends"):
                continue
            ops = _text_search_operands(expr)
            if ops is None:
                continue
            var, _, literal, ci, _flags, _str = ops
            if var is None or literal is None:
                continue
            # Built exactly as `filter_pushdown` builds it, so the count is over
            # the set the query will actually match. Diverging here would
            # estimate one predicate and run another.
            # An unservable needle is not pushed at all (see `text_needle`), so
            # there is nothing here to estimate — and probing it would pay the
            # very scan the decline exists to avoid. The gate and the emitter
            # must accept EXACTLY the same expressions; this is that agreement,
            # in the direction issues/054 and issues/058 got wrong.
            from .text_needle import is_servable
            if not is_servable(name, literal, _str):
                continue
            esc = _esc(_like_escape(literal))
            like = "ILIKE" if ci else "LIKE"
            if name == "contains":
                cond = f"term_text {like} '%{esc}%'"
            elif name == "strstarts":
                cond = f"term_text {like} '{esc}%'"
            else:
                cond = f"term_text {like} '%{esc}'"
            # Literal-only, as the push-down emits it (`issues/383`).
            cond = f"term_type = 'L' AND ({cond})"

            for bgp in _bgps(plan):
                hit = object_leaf(bgp, var, aliases)
                p_uuid = hit[1] if hit else None
                if p_uuid:
                    out.add((p_uuid, cond))
                    break
    return out


def _filters(node, depth: int = 0):
    from .ir import KIND_FILTER
    if node is None or depth > 10:
        return
    if node.kind == KIND_FILTER:
        yield node
    for c in (node.children or []):
        yield from _filters(c, depth + 1)


def has_unservable_text(plan) -> bool:
    """Does any text-search FILTER carry a needle the trigram index cannot serve?

    Asked before emit, to decide whether measuring the term table is worth a
    round trip. It cannot decide the REFUSAL — `bgp_is_unbounded` reads
    `tagged_constraints`, which `push_filters` has not written yet — so it
    deliberately over-answers, and the cost of a false yes is one `reltuples`
    lookup.
    """
    from .filter_pushdown import _text_search_operands
    from .text_needle import flags_text, is_servable
    from ..jena_sparql.jena_types import ExprFunction

    for filt in _filters(plan):
        for expr in (filt.filter_exprs or []):
            if not isinstance(expr, ExprFunction):
                continue
            ops = _text_search_operands(expr)
            if ops is None:
                continue
            _var, name, literal, _ci, _flags, _str = ops
            if literal is not None and not is_servable(name, literal, _str,
                                                       flags_text(_flags)):
                return True
    return False


def needed_pairs(plan, aliases) -> set:
    """Every constant (predicate, object) uuid pair the plan binds at a leaf.

    The generator resolves any of these that `quad_stats` lacks. That preload is
    deliberately capped at the 10,000 *least common* pairs
    (`ORDER BY row_count ASC LIMIT 10000`) because that is what join reordering
    needs — so a common pair such as (vitaltype, KGEntity) is simply absent, and
    absence is indistinguishable from "rare". The gate needs the anchor's real
    candidate count as its denominator, so it has to be fetched.
    """
    out = set()
    for bgp in _bgps(plan):
        for p_term, o_term in _constant_pairs(bgp):
            p_uuid = _term_uuid(aliases, *p_term)
            o_uuid = _term_uuid(aliases, *o_term)
            if p_uuid and o_uuid:
                out.add((p_uuid, o_uuid))
    return out


def _bgps(node, depth: int = 0):
    from .ir import KIND_BGP
    if node is None or depth > 8:
        return
    if node.kind == KIND_BGP:
        yield node
    for c in (node.children or []):
        yield from _bgps(c, depth + 1)


_QUAD_KINDS = ("quad", "edge", "frame_slot")


def _split_bgp(bgp: PlanV2, key: str) -> Optional[PlanV2]:
    """Partition one BGP into JOIN(anchor, rest) around `key`, or None.

    The anchor is every quad table binding `key` and nothing else; the rest is
    everything remaining. The cross-link constraint between them is dropped —
    the EXISTS correlation replaces it.

    Returns None whenever the shape is not clean, since the whole value here is
    an optimisation and a wrong split is a wrong answer.
    """
    from .ir import TableRef, VarSlot

    slot = bgp.var_slots.get(key)
    if not slot or len(slot.positions or []) < 2:
        return None

    bound: dict = {}
    for var, vs in bgp.var_slots.items():
        for alias, _col in (vs.positions or []):
            bound.setdefault(alias, set()).add(var)

    quad_aliases = {t.alias for t in bgp.tables if t.kind in _QUAD_KINDS}
    anchor_aliases = {a for a in quad_aliases if bound.get(a) == {key}}
    rest_aliases = quad_aliases - anchor_aliases
    if not anchor_aliases or not rest_aliases:
        return None
    # The probe correlates on `key`, so the rest must bind it somewhere.
    if not any(key in bound.get(a, set()) for a in rest_aliases):
        return None

    a_pos = [(al, c) for al, c in slot.positions if al in anchor_aliases]
    r_pos = [(al, c) for al, c in slot.positions if al in rest_aliases]
    if not a_pos or not r_pos:
        return None

    anchor = PlanV2(kind=KIND_BGP)
    rest = PlanV2(kind=KIND_BGP)
    for t in bgp.tables:
        if t.kind in _QUAD_KINDS:
            (anchor if t.alias in anchor_aliases else rest).tables.append(t)

    # The key's term table has to hang off a column the anchor actually has, so
    # repoint its join rather than reusing a join_col naming a rest alias.
    term_tr = next((t for t in bgp.tables if t.alias == slot.term_ref_id), None)
    if term_tr is not None:
        anchor.tables.append(TableRef(
            ref_id=term_tr.ref_id, kind="term", table_name=term_tr.table_name,
            join_col=f"{a_pos[0][0]}.{a_pos[0][1]}", alias=term_tr.alias))

    anchor.var_slots[key] = VarSlot(name=key, positions=a_pos,
                                    term_ref_id=slot.term_ref_id)
    rest.var_slots[key] = VarSlot(name=key, positions=r_pos)
    for var, vs in bgp.var_slots.items():
        if var == key:
            continue
        rest.var_slots[var] = vs
        tt = next((t for t in bgp.tables if t.alias == vs.term_ref_id), None)
        if tt is not None:
            rest.tables.append(tt)

    def _refs(sql: str, aliases_: Set[str]) -> bool:
        # Constraints are SQL strings in the IR, so alias membership is the only
        # test available. Aliases are generator-issued (q0, mv1, …), which makes
        # the prefix match unambiguous.
        return any(f"{a}." in sql for a in aliases_)

    for tag, c in (bgp.tagged_constraints or []):
        if tag in anchor_aliases and not _refs(c, rest_aliases):
            anchor.tagged_constraints.append((tag, c))
        elif tag in rest_aliases and not _refs(c, anchor_aliases):
            rest.tagged_constraints.append((tag, c))
    for c in (bgp.constraints or []):
        in_a, in_r = _refs(c, anchor_aliases), _refs(c, rest_aliases)
        if in_a and not in_r:
            anchor.constraints.append(c)
        elif in_r and not in_a:
            rest.constraints.append(c)

    for (al, col), v in (bgp.leaf_terms or {}).items():
        (anchor if al in anchor_aliases else rest).leaf_terms[(al, col)] = v
    for (al, col), v in (bgp.range_leaves or {}).items():
        (anchor if al in anchor_aliases else rest).range_leaves[(al, col)] = v

    logger.info("semijoin: split BGP on ?%s — anchor %s, probe %s",
                key, sorted(anchor_aliases), sorted(rest_aliases))
    return PlanV2(kind=KIND_JOIN, children=[anchor, rest])


def _split_anchors(node: Optional[PlanV2], distinct_seen: bool,
                   key: Optional[str], undo: List[tuple]) -> None:
    """Find `DISTINCT … BGP` chains and split the BGP into a JOIN.

    Whether a two-child JOIN exists at all turns out to depend on the caller's
    entity type: a generic vitaltype anchor is emitted as its own group and
    collects into a separate BGP, while a specific one folds into the same basic
    graph pattern as the rest of the criteria. The rewrite was therefore skipped
    entirely on the commoner shape — 24.5s versus 4ms on identical criteria
    (issues/045). Nothing about the rewrite requires two BGPs; it only requires
    being able to see the boundary, so put one there.
    """
    if node is None:
        return
    if node.kind in (KIND_DISTINCT, KIND_REDUCED):
        distinct_seen = True
    if node.kind == KIND_PROJECT and node.project_vars is not None:
        key = node.project_vars[0] if len(node.project_vars) == 1 else None

    for i, child in enumerate(list(node.children or [])):
        if child.kind == KIND_BGP and distinct_seen and key:
            split = _split_bgp(child, key)
            if split is not None:
                node.children[i] = split
                undo.append((node, i, child, split))
                continue
        _split_anchors(child, distinct_seen, key, undo)


def _under_limit(node: Optional[PlanV2], target: PlanV2, key: Optional[str],
                 limited: bool = False, depth: int = 0) -> bool:
    """Whether `target` is reached through a LIMIT that can stop evaluation
    early. GROUP BY needs every row; so does ORDER BY, unless it orders only
    by the split's key, which the anchor delivers in order (KGQuery's
    `ORDER BY ?entity LIMIT 25`: 9 ms as a split)."""
    if node is None or depth > 40:
        return False
    if node is target:
        return limited
    if node.kind == KIND_SLICE and (node.limit or -1) >= 0:
        limited = True
    elif node.kind == KIND_GROUP:
        limited = False
    elif node.kind == KIND_ORDER:
        from .ir import TiebreakVar           # a page's tiebreak is not the user's order
        conds = [c for c in (node.order_conditions or [])
                 if not isinstance(c[0] if isinstance(c, (tuple, list)) else c, TiebreakVar)]
        def _name(c):
            e = c[0] if isinstance(c, (tuple, list)) else c
            return e if isinstance(e, str) else getattr(e, "var", None)
        by_key = bool(conds) and all(_name(c) == key for c in conds)
        limited = limited and by_key
    return any(_under_limit(c, target, key, limited, depth + 1)
               for c in (node.children or []))


def mark_semijoins(plan: PlanV2, aliases=None) -> PlanV2:
    """Annotate the JOINs that can be emitted as existence tests."""
    # Split first so the walk has a boundary to work with, then UNDO any split
    # the walk did not go on to mark.
    #
    # A split BGP is only equivalent to the original as a semi-join. The split
    # drops the cross-link constraint tying the two halves together, because
    # the EXISTS correlation replaces it — so if the gate then declines and the
    # node stays an ordinary JOIN, that constraint is simply gone. Measured: a
    # criterion at 1.0% selectivity fell below MIN_SELECTIVITY, kept the split
    # as a plain join, and returned 0 rows instead of 96. Reverting is what
    # makes the split safe to attempt speculatively.
    undo: List[tuple] = []
    _split_anchors(plan, False, None, undo)

    marked: List[PlanV2] = []
    _walk(plan, needed=_root_needed(plan), distinct_node=None, marked=marked,
          aliases=aliases)

    reverted = 0
    for parent, i, original, split in undo:
        if not split.hints.get('semijoin'):
            parent.children[i] = original
            reverted += 1
            continue
        # A MARKED split is priced too (`issues/293` stage 6): its anchor is
        # chosen structurally, and where the generator's cardinality model
        # predicts the merged join far cheaper, the original BGP goes back.
        # Never fails the query: the split stands if the model raises.
        # Under a LIMIT the probe stops once the page is full: the split costs
        # a few hundred probes, not one per anchor row, and the model prices
        # the full evaluation. Reverting there took mql_edge_page from 12 ms to
        # 14 s while the same gate took its COUNT from > 300 s to 65 s.
        key = next((k for k in (split.children[1].var_slots or {})
                    if k in (split.children[0].var_slots or {})), None)
        if _under_limit(plan, split, key):
            continue
        try:
            from .bgp_cardinality import semijoin_is_cheaper
            keep = key is None or aliases is None or semijoin_is_cheaper(
                original, split, key, aliases)
        except Exception as exc:
            logger.warning("semijoin model gate failed, keeping the split: %s", exc)
            keep = True
        if not keep:
            parent.children[i] = original
            split.hints.pop('semijoin', None)
            if split in marked:
                marked.remove(split)
            reverted += 1

    if marked:
        logger.info("semijoin: marked %d join(s) (%d split BGP, %d reverted)",
                    len(marked), len(undo) - reverted, reverted)
    else:
        # Declining is worth a line. Every defect found in this pass so far has
        # been silent — a dropped leaf_terms field, an unseen range, an
        # unreachable BGP — and each cost 24s+ per query while looking healthy.
        logger.info("semijoin: no join rewritten (%d BGP split(s) reverted)",
                    reverted)
    return plan


def _root_needed(plan: PlanV2) -> Set[str]:
    try:
        return set(compute_scope(plan).all_visible)
    except Exception:
        return set()


def _expr_list_vars(exprs) -> Set[str]:
    out: Set[str] = set()
    for e in (exprs or []):
        try:
            out |= vars_in_expr(e)
        except Exception:
            pass
    return out


def _order_key_vars(plan: PlanV2) -> Set[str]:
    out: Set[str] = set()
    for key, _direction in (plan.order_conditions or []):
        if isinstance(key, str):
            out.add(key)
        else:
            try:
                out |= vars_in_expr(key)
            except Exception:
                pass
    return out


def _pushable_range_var(expr) -> Optional[str]:
    """Variable of a range comparison that `filter_pushdown` will consume.

    Defers to `filter_pushdown._numeric_var` rather than restating the shape.
    This gate and that emitter MUST accept exactly the same expressions: the
    gate drops the variable from `needed` on the promise the filter will be
    pushed, and if the push declines the variable is gone.

    Restating it here is how DATETIME ranges came to be uniquely slow. The
    emitter's `_numeric_var` was widened to accept datetime literals — without
    which the `dt_val` branch below it was unreachable — but this copy still
    tested `_numeric_literal` alone. So a datetime range was pushed and yet the
    gate kept `?val` live, the semi-join declined, two-phase paging declined,
    and the plan fell back to a blocking sort whose cost is its match set:

        lt/DateTime    28,524 matching terms     9,527 ms
        lte/DateTime   28,524 matching terms    11,029 ms
        gt/DateTime   380,493 matching terms    TIMED OUT
        gte/DateTime  380,493 matching terms    TIMED OUT

    which is the 13.3x match-set ratio `issues/053` measured, and why the broad
    side was hopeless while the narrow side merely hurt. Same failure as
    issues/054, 058 and the `contains` fold — four times now, always two ends of
    one predicate drifting apart.
    """
    try:
        from .filter_pushdown import _numeric_var
    except Exception:
        return None
    return _numeric_var(expr)


def _walk(node: Optional[PlanV2], needed: Set[str],
          distinct_node: Optional[PlanV2], marked: List[PlanV2],
          aliases=None, pushable_vars: Set[str] = frozenset()) -> None:
    """`distinct_node` is the nearest enclosing DISTINCT, or None.

    `pushable_vars` are variables referenced only by numeric-range FILTERs that
    will be pushed into the BGP, so they do not have to survive a semi-join.
    """
    if node is None:
        return

    kind = node.kind

    if kind in (KIND_DISTINCT, KIND_REDUCED):
        _walk(node.child, needed, node, marked, aliases, pushable_vars)
        return

    if kind == KIND_PROJECT:
        proj = set(node.project_vars or []) or needed
        _walk(node.child, proj, distinct_node, marked, aliases, pushable_vars)
        return

    if kind == KIND_SLICE:
        _walk(node.child, needed, distinct_node, marked, aliases, pushable_vars)
        return

    if kind == KIND_ORDER:
        _walk(node.child, needed | _order_key_vars(node), distinct_node,
              marked, aliases)
        return

    if kind == KIND_FILTER:
        # A numeric range is pushed into the probed BGP and evaluated there, so
        # its variable need not survive the join. That is only safe because the
        # emit side (emit_slice._emit_two_phase) pushes the filter and then
        # CHECKS it was consumed, falling back if not — without that check this
        # exclusion returns rows that do not satisfy the criterion.
        pushable, kept = set(), set()
        for expr in (node.filter_exprs or []):
            v = _pushable_range_var(expr)
            if v is None:
                # `!=` is pushable too, as a NOT IN over the equality set. Both
                # ends have to recognise exactly the same expressions or the
                # gate marks a join whose filter then fails to push, which is
                # how `gt` became uniquely slow (issues/054) — so this defers to
                # filter_pushdown's own predicate rather than restating it.
                try:
                    from .filter_pushdown import (
                        _inequality_var, _in_var, _text_search_var)
                    v = (_inequality_var(expr) or _in_var(expr)
                         or _text_search_var(expr))
                except Exception:
                    v = None
            if v is not None:
                pushable.add(v)
            else:
                kept |= _expr_list_vars([expr])
        # A variable something ABOVE the filter also wants has to survive the
        # join regardless of whether the filter is pushed — a semi-join collapses
        # the right side to its join key, so a projected value could not be
        # produced from it. `needed` here is exactly what is wanted above.
        pushable -= needed
        _walk(node.child, needed | kept, distinct_node, marked, aliases,
              pushable_vars | pushable)
        return

    if kind == KIND_EXTEND:
        extra = set()
        if node.extend_expr is not None:
            extra = _expr_list_vars([node.extend_expr])
        _walk(node.child, needed | extra, distinct_node, marked, aliases, pushable_vars)
        return

    if kind == KIND_GROUP:
        # Aggregates count rows, so collapsing duplicates below is never safe.
        for child in (node.children or []):
            _walk(child, _root_needed(node), None, marked, aliases)
        return

    if kind == KIND_JOIN and len(node.children or []) == 2:
        left, right = node.children[0], node.children[1]
        left_vars = compute_scope(left).all_visible
        right_vars = compute_scope(right).all_visible
        shared = left_vars & right_vars
        right_private = right_vars - left_vars

        if (distinct_node is not None
                and len(shared) == 1
                and not (right_private & (needed - pushable_vars))
                and left.kind != KIND_TABLE
                and right.kind != KIND_TABLE
                and not _contains_values(right)
                and _selective_enough(left, right, aliases)):
            node.hints['semijoin'] = True
            marked.append(node)
            logger.debug("semijoin: shared=%s right_private=%s",
                         sorted(shared), sorted(right_private))

        _walk(left, needed | shared, distinct_node, marked, aliases, pushable_vars)
        _walk(right, needed | shared, distinct_node, marked, aliases, pushable_vars)
        return

    for child in (node.children or []):
        sub_needed = needed
        sub_distinct = distinct_node
        if kind in (KIND_LEFT_JOIN, KIND_UNION, KIND_MINUS):
            sub_needed = needed | compute_scope(node).all_visible
            sub_distinct = None
        _walk(child, sub_needed, sub_distinct, marked, aliases, pushable_vars)


def _contains_values(node: Optional[PlanV2], depth: int = 0) -> bool:
    """True if the subtree contains a VALUES table (UNDEF semantics)."""
    if node is None or depth > 12:
        return False
    if node.kind == KIND_TABLE:
        return True
    return any(_contains_values(c, depth + 1) for c in (node.children or []))


def _selective_enough(left, right, aliases) -> bool:
    """Would probing beat the join for this criteria set?

    Compares the probed side's estimated match count against the anchor's
    candidate count. Unknown counts mean no — defaulting to the set-based plan,
    which is merely proportional to the match set rather than catastrophic.
    """
    if aliases is None:
        return False
    matches, _ = _leaf_rows_detail(right, aliases)
    candidates, candidates_saturated = _leaf_rows_detail(left, aliases)
    if not matches or not candidates:
        return False
    if candidates_saturated:
        # The anchor's count hit `_PAIR_COUNT_CAP`, so it is a LOWER BOUND and
        # the real denominator is larger. That makes the computed ratio an
        # OVER-estimate, and over-estimating is the direction that probes when
        # it should join — the 2.7 ms -> 54,949 ms failure this gate exists to
        # prevent.
        #
        # Refusing loses nothing, because the arithmetic is decided either way:
        # true_sel = matches / true_candidates <= matches / CAP. If that upper
        # bound is already below the threshold the answer is "join"; if it is
        # above, the true value can be anywhere at or below it and is unknown —
        # and unknown means the set-based plan, per this function's contract.
        #
        # Probe-side saturation is handled by the coherence check below, NOT
        # by an argument that it is safe. An earlier version of this comment
        # claimed a saturated `matches` "understates the ratio, which errs
        # toward the join". That is wrong, and measured wrong: `_leaf_rows`
        # returns the smallest leaf it could MEASURE, not a bound on the
        # probe's match count, so when the selective leaf is unmeasurable it
        # falls back to a larger unrelated leaf. Observed on production data
        # for a slot value absent from the term table: true matches 0,
        # `matches` reported as 50,000.
        logger.debug("semijoin selectivity: anchor count %d is saturated at the "
                     "count cap — denominator is a lower bound, declining",
                     candidates)
        return False
    sel = matches / candidates
    if sel > 1.0:
        # INCOHERENT, not merely large. A semi-join's probe RESTRICTS its
        # anchor, so the match count cannot exceed the candidate count — this
        # ratio is only reachable when the two numbers came from different
        # leaves and are not comparable. It is the signature of a selective
        # leaf that could not be measured at all: `_leaf_rows` skips it and
        # returns the next leaf it can measure, which may be anything.
        #
        # Measured on production, `CtRefSFLeadId` bound to a value absent from
        # the term table: 50000/76 = 657.895 -> probe. True matches: 0.
        #
        # Refusing is the module's stated default — an unmeasurable side means
        # unknown, and unknown means the set-based plan. Cheap to check and it
        # catches the whole class regardless of WHY the leaf was unmeasurable,
        # where the saturation test above catches only one cause.
        logger.debug("semijoin selectivity: %d/%d = %.3f is > 1 and therefore "
                     "not a selectivity — the two counts came from different "
                     "leaves, declining", matches, candidates, sel)
        return False
    ok = sel >= MIN_SELECTIVITY
    logger.debug("semijoin selectivity: %d/%d = %.3f -> %s",
                 matches, candidates, sel, "probe" if ok else "join")
    return ok
