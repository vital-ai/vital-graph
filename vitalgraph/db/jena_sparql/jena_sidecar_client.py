"""
HTTP client for the Jena SPARQL compiler sidecar.

Sends SPARQL strings to the sidecar's /v1/sparql/compile endpoint
and returns the raw JSON response dict.
"""

import os
import logging
import time
from typing import Optional, Dict, Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://localhost:7070"
DEFAULT_TIMEOUT = 10.0
MAX_INPUT_BYTES = 1_000_000  # 1 MB

# DIAGNOSTICS: `VG_SPARQL_CAPTURE=<file>` appends every SPARQL string sent for
# compilation, one JSON object per line, so a workload's real query shapes can be
# collected and replayed (the planner's corpus, planning_planner/09 principle 7).
# Off unless set; a capture failure is logged and never fails the query.
_CAPTURE_PATH = os.getenv("VG_SPARQL_CAPTURE") or None


def _capture(sparql: str) -> None:
    import json
    try:
        with open(_CAPTURE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "sparql": sparql}) + "\n")
    except Exception as exc:  # diagnostics only
        logger.warning("VG_SPARQL_CAPTURE: could not append to %s: %s", _CAPTURE_PATH, exc)



def _raise_for_status(resp: "httpx.Response") -> None:
    """`raise_for_status`, keeping the sidecar's own error code and message.

    The sidecar answers a refusal with a JSON body (`{"error": {"code",
    "message"}}`, e.g. 413 `INPUT_TOO_LARGE`). httpx's message carries only the
    status line, so the reason was lost on the way to the caller
    (`issues/376` item 12).
    """
    if resp.is_success:
        return
    detail = ""
    try:
        err = (resp.json() or {}).get("error") or {}
        if isinstance(err, dict):
            detail = " ".join(str(x) for x in (err.get("code"), err.get("message")) if x)
    except Exception:
        detail = (resp.text or "")[:200]
    msg = f"Sidecar returned HTTP {resp.status_code}"
    if detail:
        msg += f": {detail}"
    raise httpx.HTTPStatusError(msg, request=resp.request, response=resp)

class SidecarClient:
    """
    Synchronous HTTP client for the Jena SPARQL compiler sidecar.

    Usage:
        client = SidecarClient()
        result = client.compile("SELECT ?s WHERE { ?s ?p ?o } LIMIT 10")
        # result is the full JSON dict from the sidecar
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.base_url = (
            base_url
            or os.environ.get("SPARQL_COMPILER_URL", DEFAULT_URL)
        )
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={"Content-Type": "application/json"},
        )
        logger.info("SidecarClient: %s (timeout=%.1fs)", self.base_url, self.timeout)

    def close(self):
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def compile(self, sparql: str) -> Dict[str, Any]:
        """
        Send a SPARQL string to the sidecar for parsing and compilation.

        Args:
            sparql: SPARQL query or update string.

        Returns:
            The full JSON response dict from the sidecar. On success the dict
            has ``ok=True`` and ``phases`` containing the parsed/compiled
            artifacts. On parse error ``ok=False`` with ``error`` details.

        Raises:
            ValueError: If the input exceeds the size limit.
            httpx.HTTPStatusError: On non-2xx HTTP responses.
            httpx.RequestError: On connection or timeout errors.
        """
        if not sparql:
            raise ValueError("SPARQL input must be a non-empty string")
        if len(sparql.encode("utf-8")) > MAX_INPUT_BYTES:
            raise ValueError(
                f"SPARQL input exceeds {MAX_INPUT_BYTES} byte limit"
            )

        if _CAPTURE_PATH and "urn:cparam:" not in sparql:   # the compile cache captured the original
            _capture(sparql)
        t0 = time.monotonic()
        resp = self._client.post(
            "/v1/sparql/compile",
            json={"sparql": sparql},
        )
        elapsed_ms = (time.monotonic() - t0) * 1000

        _raise_for_status(resp)
        data = resp.json()

        logger.debug(
            "sidecar compile %.1fms ok=%s hash=%s",
            elapsed_ms,
            data.get("ok"),
            # `or {}`, not a default: on an error response the key is
            # PRESENT with value null, and `.get(k, {})` returns the null. This
            # line then raised AttributeError from inside a DEBUG log call —
            # crashing the request and replacing the sidecar's actual parse
            # error with a traceback about NoneType. Seen while checking that
            # a blank node in DELETE DATA is rejected: it is, and the reason
            # was unreadable.
            (data.get("input") or {}).get("sparqlHash", "?"),
        )
        return data


class AsyncSidecarClient:
    """
    Async HTTP client for the Jena SPARQL compiler sidecar.

    Usage:
        client = AsyncSidecarClient()
        result = await client.compile("SELECT ?s WHERE { ?s ?p ?o } LIMIT 10")
        await client.close()
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.base_url = (
            base_url
            or os.environ.get("SPARQL_COMPILER_URL", DEFAULT_URL)
        )
        self.timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={"Content-Type": "application/json"},
        )
        logger.info("AsyncSidecarClient: %s (timeout=%.1fs)", self.base_url, self.timeout)

    async def close(self):
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def compile(self, sparql: str) -> Dict[str, Any]:
        """
        Send a SPARQL string to the sidecar for parsing and compilation.

        Args:
            sparql: SPARQL query or update string.

        Returns:
            The full JSON response dict from the sidecar.

        Raises:
            ValueError: If the input exceeds the size limit.
            httpx.HTTPStatusError: On non-2xx HTTP responses.
            httpx.RequestError: On connection or timeout errors.
        """
        if not sparql:
            raise ValueError("SPARQL input must be a non-empty string")
        if len(sparql.encode("utf-8")) > MAX_INPUT_BYTES:
            raise ValueError(
                f"SPARQL input exceeds {MAX_INPUT_BYTES} byte limit"
            )

        if _CAPTURE_PATH and "urn:cparam:" not in sparql:   # the compile cache captured the original
            _capture(sparql)
        t0 = time.monotonic()
        resp = await self._client.post(
            "/v1/sparql/compile",
            json={"sparql": sparql},
        )
        elapsed_ms = (time.monotonic() - t0) * 1000

        _raise_for_status(resp)
        data = resp.json()

        logger.debug(
            "async sidecar compile %.1fms ok=%s hash=%s",
            elapsed_ms,
            data.get("ok"),
            # `or {}`, not a default: on an error response the key is
            # PRESENT with value null, and `.get(k, {})` returns the null. This
            # line then raised AttributeError from inside a DEBUG log call —
            # crashing the request and replacing the sidecar's actual parse
            # error with a traceback about NoneType. Seen while checking that
            # a blank node in DELETE DATA is rejected: it is, and the reason
            # was unreadable.
            (data.get("input") or {}).get("sparqlHash", "?"),
        )
        return data
