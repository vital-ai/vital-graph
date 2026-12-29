"""Refuse request text PostgreSQL cannot take, for every route, with a 422.

`issues/379`. `issues/376` refused NUL (U+0000) and lone surrogates
(U+D800-U+DFFF) on the three paths that had shown them: the triples endpoint,
SPARQL and import. Every other route still passed such text to asyncpg, and
answered HTTP 500 with `invalid byte sequence for encoding "UTF8": 0x00` (a
NUL) or a `UnicodeEncodeError` (a lone surrogate). The first one seen was
`GET /api/registry/identifiers/lookup?value=a%40example.com%00`.

There are well over a hundred routes, so the check sits here, in front of all
of them, rather than in each. The answer is the one FastAPI already gives a
malformed parameter: HTTP 422 with a `detail` list naming where the bad text
is. The route never runs.

WHAT IS CHECKED
---------------
* The path, and every query parameter name and value. Starlette decodes the
  query with `errors="replace"`, so a lone surrogate cannot arrive this way; a
  `%00` can, and is what this catches.
* A JSON body (`application/json`, `*+json`): every string, key or value, at
  any depth. JSON writes these as `\\u0000` / `\\ud800` escapes, so the bytes
  are searched for those first and parsed only on a hit. A body with no such
  escape -- nearly all of them -- costs one regex pass over its bytes.
  Non-BMP characters (emoji) arrive as surrogate PAIRS under `ensure_ascii`,
  which hit the pre-check, parse, and pass: a pair decodes to one valid
  character.
* A form body (`application/x-www-form-urlencoded`): names and values.

Anything else -- multipart uploads, `application/sparql-query`, N-Triples,
octet streams -- is passed through unread and unbuffered. Their routes check
their own text (`issues/376`), and buffering an upload here would hold it in
memory.

A body that does not parse is passed through as well: the route's own JSON
handling answers it, exactly as before.

ORDER: innermost of the app's middleware, so CORS headers, metrics and the
request bounds all apply to the 422 too, and the body this reads is the one
`RequestBoundsMiddleware` replays.
"""

import json
import logging
import re
from typing import Any, List, Optional, Tuple
from urllib.parse import parse_qsl

from vitalgraph.utils.text_guard import bad_text_reason

logger = logging.getLogger(__name__)

# A JSON escape that could decode to a NUL or to half of a surrogate pair.
# Over-matches by design (an escaped backslash before "u0000" is the literal
# text \u0000, which is fine): a hit only means "parse and look".
_SUSPECT_JSON = re.compile(rb"\\u(?:0000|[dD][89a-fA-F])")


def _content_type(scope) -> str:
    for name, value in scope.get("headers") or ():
        if name == b"content-type":
            return value.decode("latin-1").split(";", 1)[0].strip().lower()
    return ""


def _is_json(ctype: str) -> bool:
    return ctype == "application/json" or ctype.endswith("+json")


def _is_form(ctype: str) -> bool:
    return ctype == "application/x-www-form-urlencoded"


def _first_bad_in_pairs(pairs, where: str) -> Optional[Tuple[List[Any], str]]:
    for name, value in pairs:
        for text in (name, value):
            reason = bad_text_reason(text)
            if reason:
                return [where, name], reason
    return None


def _first_bad_in_json(doc: Any) -> Optional[Tuple[List[Any], str]]:
    """Depth-first, without recursion: a body can nest deeper than the stack."""
    stack: List[Tuple[List[Any], Any]] = [(["body"], doc)]
    while stack:
        loc, node = stack.pop()
        if isinstance(node, str):
            reason = bad_text_reason(node)
            if reason:
                return loc, reason
        elif isinstance(node, dict):
            for key, value in node.items():
                reason = bad_text_reason(key)
                if reason:
                    return loc + [key], f"key {reason}"
                stack.append((loc + [key], value))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                stack.append((loc + [i], value))
    return None


def find_bad_text(scope, body: Optional[bytes]) -> Optional[Tuple[List[Any], str]]:
    """`(loc, reason)` for the first text PostgreSQL cannot take, else None."""
    reason = bad_text_reason(scope.get("path", ""))
    if reason:
        return ["path"], reason
    query = scope.get("query_string") or b""
    if query:
        found = _first_bad_in_pairs(
            parse_qsl(query.decode("latin-1"), keep_blank_values=True), "query")
        if found:
            return found
    if not body:
        return None
    ctype = _content_type(scope)
    if _is_json(ctype):
        if b"\x00" not in body and not _SUSPECT_JSON.search(body):
            return None
        try:
            doc = json.loads(body)
        except ValueError:
            return None     # malformed JSON: the route answers it, as before
        return _first_bad_in_json(doc)
    if _is_form(ctype):
        return _first_bad_in_pairs(
            parse_qsl(body.decode("latin-1"), keep_blank_values=True), "body")
    return None


def _wants_body(scope) -> bool:
    ctype = _content_type(scope)
    return _is_json(ctype) or _is_form(ctype)


async def _send_422(send, loc: List[Any], reason: str) -> None:
    body = json.dumps({"detail": [{
        "type": "invalid_text",
        "loc": loc,
        "msg": reason,
    }]}).encode("utf-8")
    await send({"type": "http.response.start", "status": 422,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class TextGuardMiddleware:
    """Pure ASGI: it must hand the body it read on to the route unchanged."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        if not _wants_body(scope):
            found = find_bad_text(scope, None)
            if found:
                await self._refuse(scope, send, *found)
                return
            await self.app(scope, receive, send)
            return

        chunks: list = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return          # gone before the route began; nothing to answer
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)

        found = find_bad_text(scope, body)
        if found:
            await self._refuse(scope, send, *found)
            return

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _refuse(scope, send, loc, reason) -> None:
        # The location, never the text: it is user data.
        path = scope.get("path", "").encode("unicode_escape").decode("ascii")
        logger.warning("refused %s %s with 422: %s %s",
                       scope.get("method"), path, loc[0], reason)
        await _send_422(send, loc, reason)
