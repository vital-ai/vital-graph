"""Run a SPARQL update and keep the reason a failed one failed.

The SPARQL write endpoints used to report every failure as "Update operation
returned false": a refused SERVICE, a 1 MB size refusal, a parse error and a
timeout all looked the same, and the reason was only in the server log
(`issues/376` item 10).
"""

from typing import Any, Optional, Tuple

from vitalgraph.utils.text_guard import bad_text_reason


async def run_sparql_update(backend: Any, space_id: str,
                            update: str) -> Tuple[bool, Optional[str]]:
    """Return `(ok, reason)`; `reason` is None on success or when unknown."""
    bad = bad_text_reason(update)
    if bad:
        # Refused here: a NUL in the statement text broke the PostgreSQL wire
        # protocol further down (`issues/376` item 7).
        return False, f"SPARQL update {bad}"
    detailed = getattr(backend, "execute_sparql_update_detailed", None)
    if detailed is not None:
        return await detailed(space_id, update)
    return bool(await backend.execute_sparql_update(space_id, update)), None
