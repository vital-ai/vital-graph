#!/usr/bin/env python3
"""Backfill `hasKGFormType` on frames written before it was stamped.

`planning_kg_model/kg_model_plan.md` §3.5. The frame create paths set it
(standalone frames Assertion, enclosed and child frames Aspect); frames written
earlier have none. This gives every such frame an explicit value:

    Aspect      a frame that is the destination of an Edge_hasEntityKGFrame or
                an Edge_hasKGFrame in its graph
    Assertion   any other frame

Entities are not touched: the server gives them no form type.

It ONLY FILLS GAPS. A frame that already carries a form type, including a
client's KGFormType_DYNAMIC / KGFormType_STRUCTURED, is never changed. So the
command is idempotent: a rerun writes only what is still unset, and an
interrupted run loses at most the batch in flight.

THE FRAMES TAB MAY CHANGE. Until now an unset frame was listed as an Assertion
when it had no `hasFrameGraphURI` and as an Aspect when it had one. The
structural rule above is the model's definition and the two disagree, e.g. a
child frame with no `hasFrameGraphURI` was listed as an Assertion. The dry run
prints `changed`, the number of frames that move tab, before anything is
written. Details: `vitalgraph/db/sparql_sql/kg_form_type_backfill.py`.

PER INSTALL. Each install runs it against its own database; nothing in the
server runs it.

    python scripts/backfill_kg_form_types.py --all --dry-run
    python scripts/backfill_kg_form_types.py --space SPACE [--space SPACE2]
    python scripts/backfill_kg_form_types.py --all \\
        [--batch-size 5000] [--statement-timeout 0] [--lock-timeout 30s]

Connection: --host/--port/--database/--user/--password (default: the docker
test stack, see devtools/target.py). The session's statement_timeout and
lock_timeout are set from the options, so a database-wide setting on one
install neither kills a long survey nor lets a batch wait indefinitely.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from devtools.target import add_pg_arguments, describe_target  # noqa: E402
from vitalgraph.db.sparql_sql.space_names import space_id_for_prefix  # noqa: E402
from vitalgraph.db.sparql_sql.space_storage_key import load_storage_keys  # noqa: E402
from vitalgraph.db.sparql_sql.kg_form_type_backfill import (  # noqa: E402
    DEFAULT_BATCH_SIZE, backfill_space, survey_space,
)

logger = logging.getLogger("backfill_kg_form_types")


async def spaces_on(conn):
    return [space_id_for_prefix(r["tablename"][: -len("_rdf_quad")]) for r in await conn.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' "
        "AND tablename LIKE '%\\_rdf\\_quad' ORDER BY tablename")]


async def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--space", action="append")
    g.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true",
                    help="survey and classify only; write nothing")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                    help="subjects per transaction (default %(default)s)")
    ap.add_argument("--statement-timeout", default="0",
                    help="session statement_timeout (default 0 = none)")
    ap.add_argument("--lock-timeout", default="30s",
                    help="session lock_timeout (default %(default)s)")
    add_pg_arguments(ap)
    a = ap.parse_args()
    print(f"🗄  target: {describe_target(a)}", flush=True)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    import asyncpg
    conn = await asyncpg.connect(host=a.host, port=a.port, database=a.database,
                                 user=a.user, password=a.password or None)
    try:
        await conn.execute("SELECT set_config('statement_timeout', $1, false)",
                           str(a.statement_timeout))
        await conn.execute("SELECT set_config('lock_timeout', $1, false)",
                           str(a.lock_timeout))
        await load_storage_keys(conn)
        targets = await spaces_on(conn) if a.all else a.space
        tot = {"frames": 0, "changed": 0, "written_frames": 0}
        for sid in targets:
            t0 = time.time()
            plan = await survey_space(conn, sid)
            if plan is None:
                logger.info("%s: no quad table, skipped", sid)
                continue
            if not plan.frames:
                if plan.frames_with_form_type:
                    logger.info("%s: nothing unset (%d frame(s) already have a "
                                "form type)", sid, plan.frames_with_form_type)
                continue
            r = await backfill_space(conn, plan, apply=not a.dry_run,
                                     batch_size=a.batch_size)
            for k in tot:
                tot[k] += r[k]
            verb = "would write" if a.dry_run else "wrote"
            logger.info(
                "%s: %s %d frame(s) [%d Aspect, %d Assertion; %d change tab]%s; "
                "already set: %d (%.1fs)", sid, verb,
                r["frames"] if a.dry_run else r["written_frames"],
                r["aspect"], r["assertion"], r["changed"],
                "" if a.dry_run else f" of {r['frames']} unset",
                r["frames_already_set"], time.time() - t0)
        if a.dry_run:
            logger.info("\nDRY RUN: %d frame(s) unset (%d change tab); re-run "
                        "without --dry-run to write", tot["frames"], tot["changed"])
        else:
            logger.info("\nwrote %d frame form type(s)", tot["written_frames"])
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()) or 0)
