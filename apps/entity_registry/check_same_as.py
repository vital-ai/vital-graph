#!/usr/bin/env python3
"""Report same-as data the registry's merge model doesn't expect. Read only.

The same-as model is directed: `A -> B` marks A merged, and resolution follows
active outgoing links to the end of the chain. Built link by link, every merged
entity has exactly one outgoing link. Two shapes fall outside that, and this
lists both; it changes nothing:

  * an entity with MORE THAN ONE active outgoing same-as link. Resolution then
    follows whichever link the database returns first, so its answer is not
    defined. Each link is listed with where its branch resolves; an operator
    decides which to retract (`PUT /api/registry/sameas/retract`).
  * an active same-as link with relationship_type `acquired_by`. An acquisition
    is a relationship, not identity: the printed calls create the `acquired_by`
    relationship and retract the same-as link (which un-merges the acquired
    entity when it has no other same-as link). Whether a given row really was an
    acquisition is the operator's call; nothing is moved automatically.

Exit 0 when neither exists, 1 otherwise, so an install can run it periodically.

    python apps/entity_registry/check_same_as.py
    python apps/entity_registry/check_same_as.py --db LIVE --ssl require
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from vitalgraph.entity_registry.entity_same_as_ops import MAX_RESOLVE_DEPTH  # noqa: E402

LINK_COLS = ("same_as_id, source_entity_id, target_entity_id, relationship_type, "
             "created_time, created_by, confidence, reason")


async def _resolve_branch(conn, start: str) -> Tuple[str, str]:
    """Where a branch starting at `start` ends: (entity, note). Follows single links only."""
    current, seen = start, {start}
    for _ in range(MAX_RESOLVE_DEPTH):
        targets = [r['target_entity_id'] for r in await conn.fetch(
            "SELECT target_entity_id FROM entity_same_as WHERE source_entity_id = $1 "
            "AND status = 'active' ORDER BY target_entity_id", current)]
        if not targets:
            return current, ""
        if len(targets) > 1:
            return current, f"branches again at {current}"
        if targets[0] in seen:
            return targets[0], "cycle"
        seen.add(targets[0])
        current = targets[0]
    return current, f"chain longer than {MAX_RESOLVE_DEPTH}"


async def multi_link_sources(conn) -> List[Dict[str, Any]]:
    """Entities with more than one active outgoing same-as link, with their links."""
    sources = [r['source_entity_id'] for r in await conn.fetch(
        "SELECT source_entity_id FROM entity_same_as WHERE status = 'active' "
        "GROUP BY 1 HAVING count(*) > 1 ORDER BY 1")]
    out = []
    for src in sources:
        links = [dict(r) for r in await conn.fetch(
            f"SELECT {LINK_COLS} FROM entity_same_as WHERE source_entity_id = $1 "
            "AND status = 'active' ORDER BY created_time, same_as_id", src)]
        for link in links:
            link['resolves_to'], link['note'] = await _resolve_branch(conn, link['target_entity_id'])
        out.append({'source_entity_id': src, 'links': links})
    return out


async def acquired_by_links(conn) -> List[Dict[str, Any]]:
    return [dict(r) for r in await conn.fetch(
        f"SELECT {LINK_COLS} FROM entity_same_as WHERE status = 'active' "
        "AND relationship_type = 'acquired_by' ORDER BY same_as_id")]


def move_calls(link: Dict[str, Any]) -> List[str]:
    """The two API calls that turn an `acquired_by` same-as link into a relationship."""
    rel = {"entity_source": link['source_entity_id'],
           "entity_destination": link['target_entity_id'],
           "relationship_type_key": "acquired_by",
           "created_by": "check_same_as"}
    retract = {"retracted_by": "check_same_as",
               "reason": "acquisition recorded as an acquired_by relationship"}
    return [
        f"POST /api/registry/relationships  {json.dumps(rel)}",
        f"PUT  /api/registry/sameas/retract?same_as_id={link['same_as_id']}  {json.dumps(retract)}",
    ]


async def check(pool, out=print) -> int:
    async with pool.acquire() as conn:
        multi = await multi_link_sources(conn)
        acquired = await acquired_by_links(conn)

    if multi:
        out(f"{len(multi)} entit{'y has' if len(multi) == 1 else 'ies have'} more than one active "
            f"outgoing same-as link (resolution follows whichever the database returns first):")
        for m in multi:
            out(f"  {m['source_entity_id']}:")
            for l in m['links']:
                note = f" ({l['note']})" if l['note'] else ""
                out(f"    same_as_id={l['same_as_id']} -> {l['target_entity_id']} "
                    f"[{l['relationship_type']}] created {l['created_time']} by {l['created_by']} "
                    f"confidence={l['confidence']} reason={l['reason']!r}; "
                    f"resolves to {l['resolves_to']}{note}")
                out(f"      to drop this link: PUT /api/registry/sameas/retract?"
                    f"same_as_id={l['same_as_id']}")
    else:
        out("no entity has more than one active outgoing same-as link")

    if acquired:
        out(f"{len(acquired)} active same-as link(s) record an acquisition (acquired_by); "
            f"an acquisition is a relationship, not identity. To move each:")
        for l in acquired:
            out(f"  same_as_id={l['same_as_id']}: {l['source_entity_id']} acquired by "
                f"{l['target_entity_id']} (created {l['created_time']} by {l['created_by']})")
            for call in move_calls(l):
                out(f"      {call}")
    else:
        out("no active same-as link uses acquired_by")

    return 1 if (multi or acquired) else 0


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", metavar="PREFIX",
                    help="target PREFIX_DB_HOST/_PORT/_NAME/_USER/_PASSWORD instead of the config profile")
    ap.add_argument("--ssl", choices=["disable", "prefer", "require", "verify-ca", "verify-full"])
    a = ap.parse_args()
    from apps.entity_registry.migrate import connect_kwargs, describe_target, get_pool
    kw = connect_kwargs(a.db, a.ssl)
    pool = await get_pool(kw, server_settings={"default_transaction_read_only": "on"})
    await describe_target(pool, kw['host'])
    try:
        return await check(pool)
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
