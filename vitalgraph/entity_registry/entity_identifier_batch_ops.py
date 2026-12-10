"""
Batch identifier operations for the Entity Registry.

    lookup_identifiers_batch   R1  who holds each (namespace, value) pair
    count_identifiers_batch    R2  distinct values per namespace per entity
    add_identifiers_batch      R4  many idempotent adds, one transaction each

Every read is a fixed number of queries per request, never one per row. Reads
tolerate duplicate identifier rows (one match per entity per pair; counts of
DISTINCT values), so they behave the same before and after the per-entity
uniqueness rollout. Database failures are raised as `BatchQueryFailed` (reads)
or reported per item as `store_failed` (writes), never flattened into an empty
or successful-looking answer.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from .entity_identifier_ops import (
    IdentifierAlreadyHeld, IdentifierClaimed, IdentifierInputInvalid, IdentifierStoreFailed,
    per_entity_index_valid, validate_identifier_input)
from .entity_same_as_ops import MAX_RESOLVE_DEPTH
from .entity_status import ACTIVE, DELETED, MERGED

if TYPE_CHECKING:
    import asyncpg


# Published limits (G8, G12). The per-pair and per-entity maxima make one pair
# always fit the response budgets: 100 holders + up to 100 canonical entities,
# x 100 identifiers = 20,000.
LIMITS: Dict[str, Any] = {
    "max_pairs_per_lookup": 1000,
    "max_entity_ids_per_count": 1000,
    "max_namespaces_per_option": 10,
    "max_entities_per_pair": {"default": 20, "max": 100},
    "max_identifiers_per_entity": {"default": 100, "max": 100},
    "max_matches_per_response": 5000,
    "max_identifiers_per_response": 20000,
    "max_items_per_add_batch": 500,
}

_MAX_PAIRS = LIMITS["max_pairs_per_lookup"]
_MAX_IDS = LIMITS["max_entity_ids_per_count"]
_MAX_NS = LIMITS["max_namespaces_per_option"]
_MAX_PER_PAIR = LIMITS["max_entities_per_pair"]["max"]
_MAX_PER_ENTITY = LIMITS["max_identifiers_per_entity"]["max"]
_MATCH_BUDGET = LIMITS["max_matches_per_response"]
_IDENT_BUDGET = LIMITS["max_identifiers_per_response"]
_MAX_ITEMS = LIMITS["max_items_per_add_batch"]

# Merge-chain outcomes (R1 `resolution`), checked in this order.
RESOLVED = "resolved"
AMBIGUOUS = "ambiguous"
CYCLE = "cycle"
DEPTH_LIMIT = "depth_limit"
DELETED_END = "deleted"


class BatchRequestInvalid(Exception):
    """The batch request itself is outside the published shape or limits (G1).

    Deliberately NOT a ValueError: the handlers report exactly this as
    `invalid_request` ("fix the request"), and any other error — an internal
    ValueError included — surfaces as a server error instead of being blamed on
    the caller.
    """


class BatchQueryFailed(Exception):
    """A batch READ did not complete (timeout, cancellation, lost connection).

    NOT "it matched nothing": the endpoint reports it as `query_failed`, a
    retryable outcome, never as `empty` (`issues/215`).
    """


def _read_failure(exc: BaseException) -> bool:
    """Is this a database-side failure of a read, as opposed to a bug?"""
    import asyncpg as _asyncpg
    from vitalgraph.utils.db_retry import DatabaseUnavailableError
    return isinstance(exc, (_asyncpg.PostgresError, _asyncpg.InterfaceError,
                            asyncio.TimeoutError, OSError, DatabaseUnavailableError))


def _check_namespaces(name: str, namespaces: Optional[Sequence[str]]) -> List[str]:
    if namespaces is None:
        return []
    if not isinstance(namespaces, (list, tuple)):
        raise BatchRequestInvalid(f"{name} must be a list of namespaces")
    out = list(dict.fromkeys(namespaces))
    if len(out) > _MAX_NS:
        raise BatchRequestInvalid(f"{name}: at most {_MAX_NS} namespaces, got {len(out)}")
    if any(not isinstance(n, str) or not n for n in out):
        raise BatchRequestInvalid(f"{name}: every namespace must be a non-empty string")
    return out


def _check_bounded_int(name: str, value: Optional[int], default: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
        raise BatchRequestInvalid(f"{name} must be an integer from 1 to {maximum}, got {value!r}")
    return value


def _echo(value: Any) -> Optional[str]:
    """An item field echoed back in its result: strings as given, anything else None."""
    return value if isinstance(value, str) else None


class IdentifierBatchMixin:
    """R1 / R2 / R4 on the registry's pool."""

    pool: "asyncpg.Pool"

    # Provided by IdentifierMixin.
    async def _add_identifier_on(self, conn, entity_id, identifier_namespace,
                                 identifier_value, is_primary=False, created_by=None,
                                 notes=None, *, index_valid, reject_deleted=False): ...

    # ------------------------------------------------------------------
    # R1: lookup by (namespace, value) pairs
    # ------------------------------------------------------------------

    async def lookup_identifiers_batch(
        self,
        pairs: Sequence[Tuple[str, str]],
        include_identifiers: Optional[Sequence[str]] = None,
        include_counts: Optional[Sequence[str]] = None,
        max_entities_per_pair: Optional[int] = None,
        max_identifiers_per_entity: Optional[int] = None,
        resolve_merged: bool = False,
    ) -> Dict[str, Any]:
        """Who holds each pair. See the plan's R1 for the response shape.

        Raises BatchRequestInvalid for a request outside the published limits and
        BatchQueryFailed when the database read fails.
        """
        if not isinstance(pairs, (list, tuple)) or not pairs:
            raise BatchRequestInvalid("pairs must be a non-empty list")
        if len(pairs) > _MAX_PAIRS:
            raise BatchRequestInvalid(f"at most {_MAX_PAIRS} pairs per request, got {len(pairs)}")
        for ns, value in pairs:
            if not isinstance(ns, str) or not ns or not isinstance(value, str) or value == "":
                raise BatchRequestInvalid("every pair needs a non-empty namespace and value")
        ident_ns = _check_namespaces("include_identifiers", include_identifiers)
        count_ns = _check_namespaces("include_counts", include_counts)
        cap = _check_bounded_int("max_entities_per_pair", max_entities_per_pair,
                                 LIMITS["max_entities_per_pair"]["default"], _MAX_PER_PAIR)
        per_entity = _check_bounded_int(
            "max_identifiers_per_entity", max_identifiers_per_entity,
            LIMITS["max_identifiers_per_entity"]["default"], _MAX_PER_ENTITY)
        include_identifiers_given = include_identifiers is not None

        # G7: one answer per distinct pair, first-occurrence order.
        unique_pairs = list(dict.fromkeys((ns, value) for ns, value in pairs))
        try:
            return await self._lookup_batch(
                unique_pairs, ident_ns, include_identifiers_given, count_ns, cap,
                per_entity, bool(resolve_merged))
        except Exception as e:
            if _read_failure(e):
                raise BatchQueryFailed(str(e)) from e
            raise

    async def _lookup_batch(self, pairs, ident_ns, include_identifiers_given, count_ns,
                            cap, per_entity, resolve_merged) -> Dict[str, Any]:
        # One read-only REPEATABLE READ snapshot over every statement below, so an
        # entity changed meanwhile can't come back half-described (e.g. a match
        # whose type / status row is gone by step 7).
        async with self.pool.acquire() as conn, \
                conn.transaction(isolation='repeatable_read', readonly=True):
            # 2. Matches: one row per holding entity per pair, ranked by status for
            #    the cap, deleted entities and duplicate rows excluded BEFORE the LIMIT.
            rows = await conn.fetch(
                "SELECT p.i, m.entity_id, m.status "
                "FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS p(ns, val, i) "
                "CROSS JOIN LATERAL ("
                "  SELECT ei.entity_id, e.status "
                "  FROM entity_identifier ei JOIN entity e ON e.entity_id = ei.entity_id "
                "  WHERE ei.identifier_namespace = p.ns AND ei.identifier_value = p.val "
                f"    AND ei.status = '{ACTIVE}' AND e.status != '{DELETED}' "
                "  GROUP BY ei.entity_id, e.status "
                f"  ORDER BY CASE e.status WHEN '{ACTIVE}' THEN 0 WHEN 'inactive' THEN 1 ELSE 2 END, "
                "    ei.entity_id "
                "  LIMIT $3) m "
                "ORDER BY p.i",
                [p[0] for p in pairs], [p[1] for p in pairs], cap + 1)

            holders: Dict[int, List[str]] = {}
            status_of: Dict[str, str] = {}
            for r in rows:
                holders.setdefault(r['i'] - 1, []).append(r['entity_id'])
                status_of[r['entity_id']] = r['status']
            capped_idx = set()
            for i, ids in holders.items():
                if len(ids) > cap:
                    capped_idx.add(i)
                    del ids[cap:]          # rank order: the extra row only marks the cap
                ids.sort()                 # output in entity_id order (G9)

            # 3. Canonical resolution, before the budget so canonicals are counted.
            resolution: Dict[str, Tuple[str, Optional[str]]] = {}
            if resolve_merged:
                merged = sorted({e for ids in holders.values() for e in ids
                                 if status_of.get(e) == MERGED})
                resolution = await self._classify_merge_chains(conn, merged)

            def pair_entities(i: int) -> List[str]:
                out = list(holders.get(i, []))
                for e in holders.get(i, []):
                    outcome, canonical = resolution.get(e, (None, None))
                    if outcome == RESOLVED and canonical not in out:
                        out.append(canonical)
                return out

            all_entities = sorted({e for i in range(len(pairs)) for e in pair_entities(i)})

            # 4. Counts over holders and resolved canonicals: rows (to size the
            #    identifiers returned, duplicates included) and distinct values (G6).
            ns_for_counts = list(dict.fromkeys(ident_ns + count_ns))
            rows_in: Dict[Tuple[str, str], int] = {}
            distinct_in: Dict[Tuple[str, str], int] = {}
            if all_entities and ns_for_counts:
                for r in await conn.fetch(
                        "SELECT entity_id, identifier_namespace AS ns, count(*) AS n_rows, "
                        "count(DISTINCT identifier_value) AS n_distinct "
                        "FROM entity_identifier WHERE entity_id = ANY($1::varchar[]) "
                        f"AND identifier_namespace = ANY($2::text[]) AND status = '{ACTIVE}' "
                        "GROUP BY 1, 2", all_entities, ns_for_counts):
                    rows_in[(r['entity_id'], r['ns'])] = r['n_rows']
                    distinct_in[(r['entity_id'], r['ns'])] = r['n_distinct']

            def ident_cost(e: str) -> int:
                if not include_identifiers_given:
                    return 0
                return min(sum(rows_in.get((e, ns), 0) for ns in ident_ns), per_entity)

            # 5. Budget: answer a prefix of the pairs; the first always fits.
            answered: List[int] = []
            counted: set = set()
            n_matches = n_idents = 0
            cut = len(pairs)
            for i in range(len(pairs)):
                new = [e for e in pair_entities(i) if e not in counted]
                add_m = len(holders.get(i, []))
                add_i = sum(ident_cost(e) for e in new)
                if answered and (n_matches + add_m > _MATCH_BUDGET
                                 or n_idents + add_i > _IDENT_BUDGET):
                    cut = i
                    break
                answered.append(i)
                counted.update(new)
                n_matches += add_m
                n_idents += add_i
            answered_entities = sorted(counted)

            # 6. Identifiers for the answered entities, per-entity max + 1 to flag truncation.
            idents: Dict[str, List[Dict[str, Any]]] = {}
            truncated: set = set()
            if include_identifiers_given and answered_entities and ident_ns:
                for r in await conn.fetch(
                        "SELECT * FROM ("
                        "  SELECT identifier_id, entity_id, identifier_namespace, identifier_value, "
                        "    is_primary, status, created_time, "
                        "    row_number() OVER (PARTITION BY entity_id "
                        "      ORDER BY identifier_namespace, identifier_id) AS rn "
                        "  FROM entity_identifier WHERE entity_id = ANY($1::varchar[]) "
                        f"    AND identifier_namespace = ANY($2::text[]) AND status = '{ACTIVE}'"
                        ") x WHERE rn <= $3 ORDER BY entity_id, rn",
                        answered_entities, ident_ns, per_entity + 1):
                    if r['rn'] > per_entity:
                        truncated.add(r['entity_id'])
                        continue
                    d = dict(r)
                    d.pop('rn')
                    idents.setdefault(r['entity_id'], []).append(d)

            # 7. Type and status of every answered entity.
            info: Dict[str, Dict[str, Any]] = {}
            if answered_entities:
                for r in await conn.fetch(
                        "SELECT e.entity_id, e.status, et.type_key FROM entity e "
                        "JOIN entity_type et ON et.type_id = e.entity_type_id "
                        "WHERE e.entity_id = ANY($1::varchar[])", answered_entities):
                    info[r['entity_id']] = {'type_key': r['type_key'], 'entity_status': r['status']}

        matched_holders = {e for i in answered for e in holders.get(i, [])}
        entities: Dict[str, Dict[str, Any]] = {}
        for e in answered_entities:
            ent: Dict[str, Any] = dict(info.get(e, {'type_key': None, 'entity_status': None}))
            if resolve_merged and e in resolution:
                outcome, canonical = resolution[e]
                ent['resolution'] = outcome
                ent['canonical_entity_id'] = canonical if outcome == RESOLVED else None
            if e not in matched_holders:
                ent['via_merge'] = True
            if include_identifiers_given:
                ent['identifiers'] = idents.get(e, [])
                ent['identifiers_truncated'] = e in truncated
            if count_ns:
                ent['counts'] = {ns: distinct_in.get((e, ns), 0) for ns in count_ns}
            entities[e] = ent

        def as_pair(i: int) -> Dict[str, str]:
            return {'namespace': pairs[i][0], 'value': pairs[i][1]}

        matches = [{'namespace': pairs[i][0], 'value': pairs[i][1], 'entity_id': e}
                   for i in answered for e in holders.get(i, [])]
        unanswered = [as_pair(i) for i in range(cut, len(pairs))]
        return {
            'status': 'found' if matches else 'empty',
            'complete': not unanswered,
            'matches': matches,
            'entities': entities,
            'not_found': [as_pair(i) for i in answered if not holders.get(i)],
            'capped': [as_pair(i) for i in answered if i in capped_idx],
            'unanswered': unanswered,
        }

    async def _classify_merge_chains(
            self, conn, seeds: List[str]) -> Dict[str, Tuple[str, Optional[str]]]:
        """Each merged seed's merge-chain outcome and, for `resolved`, its canonical end.

        Walks the chains `resolve_entity` walks (active outgoing same-as links,
        at most MAX_RESOLVE_DEPTH of them), level by level for all seeds at once,
        but looks at EVERY outgoing link instead of `LIMIT 1`, so it can say when
        the answer isn't defined. Read-only; same-as behaviour is unchanged.
        """
        if not seeds:
            return {}
        out: Dict[str, Tuple[str, Optional[str]]] = {}
        current = {s: s for s in seeds}            # seed -> entity reached so far
        visited = {s: {s} for s in seeds}
        steps = 0
        while current:
            frontier = sorted(set(current.values()))
            links: Dict[str, List[str]] = {}
            for r in await conn.fetch(
                    "SELECT source_entity_id, target_entity_id FROM entity_same_as "
                    f"WHERE source_entity_id = ANY($1::varchar[]) AND status = '{ACTIVE}'",
                    frontier):
                links.setdefault(r['source_entity_id'], []).append(r['target_entity_id'])
            nxt = {}
            for seed, at in current.items():
                targets = sorted(set(links.get(at, [])))
                if len(targets) > 1:
                    out[seed] = (AMBIGUOUS, None)
                elif not targets:
                    out[seed] = (RESOLVED, at)          # end of chain; checked for deleted below
                elif targets[0] in visited[seed]:
                    out[seed] = (CYCLE, None)
                elif steps >= MAX_RESOLVE_DEPTH:
                    out[seed] = (DEPTH_LIMIT, None)
                else:
                    visited[seed].add(targets[0])
                    nxt[seed] = targets[0]
            current = nxt
            steps += 1

        ends = sorted({c for o, c in out.values() if o == RESOLVED})
        if ends:
            deleted = {r['entity_id'] for r in await conn.fetch(
                "SELECT entity_id FROM entity WHERE entity_id = ANY($1::varchar[]) "
                f"AND status = '{DELETED}'", ends)}
            for seed, (o, c) in list(out.items()):
                if o == RESOLVED and c in deleted:
                    out[seed] = (DELETED_END, None)
        return out

    # ------------------------------------------------------------------
    # R2: distinct identifier values per namespace, by entity id
    # ------------------------------------------------------------------

    async def count_identifiers_batch(self, entity_ids: Sequence[str],
                                      namespaces: Sequence[str]) -> Dict[str, Any]:
        """Distinct active values per (entity, namespace); unknown / deleted ids apart."""
        if not isinstance(entity_ids, (list, tuple)) or not entity_ids:
            raise BatchRequestInvalid("entity_ids must be a non-empty list")
        ids = list(dict.fromkeys(entity_ids))
        if len(ids) > _MAX_IDS:
            raise BatchRequestInvalid(f"at most {_MAX_IDS} entity ids per request, got {len(ids)}")
        if any(not isinstance(e, str) or not e for e in ids):
            raise BatchRequestInvalid("every entity id must be a non-empty string")
        ns_list = _check_namespaces("namespaces", namespaces)
        if not ns_list:
            raise BatchRequestInvalid("namespaces must name at least one namespace")
        try:
            async with self.pool.acquire() as conn, \
                    conn.transaction(isolation='repeatable_read', readonly=True):
                ents = {r['entity_id']: r['status'] for r in await conn.fetch(
                    "SELECT entity_id, status FROM entity WHERE entity_id = ANY($1::varchar[])",
                    ids)}
                live = [e for e in ids if e in ents and ents[e] != DELETED]
                distinct: Dict[Tuple[str, str], int] = {}
                if live:
                    for r in await conn.fetch(
                            "SELECT entity_id, identifier_namespace AS ns, "
                            "count(DISTINCT identifier_value) AS n "
                            "FROM entity_identifier WHERE entity_id = ANY($1::varchar[]) "
                            f"AND identifier_namespace = ANY($2::text[]) AND status = '{ACTIVE}' "
                            "GROUP BY 1, 2", live, ns_list):
                        distinct[(r['entity_id'], r['ns'])] = r['n']
        except Exception as e:
            if _read_failure(e):
                raise BatchQueryFailed(str(e)) from e
            raise
        counts = {e: {ns: distinct.get((e, ns), 0) for ns in ns_list} for e in live}
        return {
            'status': 'found' if counts else 'empty',
            'counts': counts,
            'unknown_ids': [e for e in ids if e not in ents],
            'deleted_ids': [e for e in ids if ents.get(e) == DELETED],
        }

    # ------------------------------------------------------------------
    # R4: many idempotent adds
    # ------------------------------------------------------------------

    async def add_identifiers_batch(self, items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Each item an independent idempotent add, in its own transaction, in order.

        Raises BatchRequestInvalid when the request itself is rejected (no item looked
        at). A database failure before any item could be tried (no connection, the
        index-state check failing) marks EVERY item `store_failed` (retryable), so the
        response is a 200 with top-level `store_failed`, never a server error (G8a).
        """
        if not isinstance(items, (list, tuple)) or not items:
            raise BatchRequestInvalid("items must be a non-empty list")
        if len(items) > _MAX_ITEMS:
            raise BatchRequestInvalid(f"at most {_MAX_ITEMS} items per request, got {len(items)}")
        results: List[Dict[str, Any]] = []
        try:
            async with self.pool.acquire() as conn:
                try:
                    index_valid = await per_entity_index_valid(conn)
                except Exception as e:
                    if not _read_failure(e):
                        raise
                    results = self._all_store_failed(items, e)
                else:
                    for idx, item in enumerate(items):
                        results.append(await self._add_batch_item(conn, idx, item, index_valid))
        except Exception as e:
            # No connection at all (or it broke outside an item): nothing was tried.
            if results or not _read_failure(e):
                raise
            results = self._all_store_failed(items, e)
        ok = [r for r in results if r['status'] in ('created', 'already_exists')]
        if len(ok) == len(results):
            status = 'ok'
        elif ok:
            status = 'partial'
        elif any(r['status'] == 'store_failed' for r in results):
            status = 'store_failed'
        else:
            status = 'invalid_request'
        return {'status': status, 'results': results}

    @staticmethod
    def _all_store_failed(items, exc: BaseException) -> List[Dict[str, Any]]:
        msg = f"database unavailable before any item was tried ({type(exc).__name__}: {exc}); retry"
        out = []
        for idx, item in enumerate(items):
            item = item if isinstance(item, dict) else {}
            out.append({'index': idx, 'entity_id': _echo(item.get('entity_id')),
                        'identifier_namespace': _echo(item.get('identifier_namespace')),
                        'identifier_value': _echo(item.get('identifier_value')),
                        'status': 'store_failed', 'identifier': None,
                        'holder_entity_id': None, 'message': msg})
        return out

    async def _add_batch_item(self, conn, idx: int, item: Dict[str, Any],
                              index_valid: bool) -> Dict[str, Any]:
        import asyncpg as _asyncpg
        entity_id = item.get('entity_id')
        ns = item.get('identifier_namespace')
        value = item.get('identifier_value')
        base = {'index': idx, 'entity_id': _echo(entity_id),
                'identifier_namespace': _echo(ns), 'identifier_value': _echo(value)}
        try:
            if not isinstance(entity_id, str) or not entity_id:
                raise IdentifierInputInvalid("entity_id is required")
            if not isinstance(ns, str) or not isinstance(value, str):
                raise IdentifierInputInvalid("identifier_namespace and identifier_value must be strings")
            validate_identifier_input(ns, value)
            row = await self._add_identifier_on(
                conn, entity_id, ns, value, bool(item.get('is_primary', False)),
                item.get('created_by'), item.get('notes'),
                index_valid=index_valid, reject_deleted=True)
            return {**base, 'status': 'created', 'identifier': row,
                    'holder_entity_id': None, 'message': ''}
        except IdentifierAlreadyHeld as e:
            return {**base, 'status': 'already_exists', 'identifier': e.identifier,
                    'holder_entity_id': e.holder, 'message': str(e)}
        except IdentifierClaimed as e:
            return {**base, 'status': 'already_exists', 'identifier': None,
                    'holder_entity_id': e.holder, 'message': str(e)}
        except IdentifierStoreFailed as e:
            return {**base, 'status': 'store_failed', 'identifier': None,
                    'holder_entity_id': None, 'message': str(e)}
        except IdentifierInputInvalid as e:
            return {**base, 'status': 'invalid_request', 'identifier': None,
                    'holder_entity_id': None, 'message': str(e)}
        except (_asyncpg.PostgresError, _asyncpg.InterfaceError, asyncio.TimeoutError,
                OSError) as e:
            return {**base, 'status': 'store_failed', 'identifier': None,
                    'holder_entity_id': None, 'message': f"{type(e).__name__}: {e}"}
