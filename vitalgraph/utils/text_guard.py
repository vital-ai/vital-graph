"""Refuse text PostgreSQL cannot store, before it reaches PostgreSQL.

Two kinds of character got through every write path and failed late, with
a PostgreSQL or encoder error instead of a refusal (`issues/376` items 7-8):

* U+0000 (NUL). PostgreSQL `text` cannot hold it. REST answered HTTP 500,
  imports failed with the raw `invalid byte sequence for encoding "UTF8":
  0x00`, and SPARQL broke the wire protocol ("insufficient data left in
  message").
* A lone UTF-16 surrogate (U+D800-U+DFFF, e.g. JSON `"\\ud800"`). It is not a
  Unicode scalar value, cannot be encoded as UTF-8, and gave a 500
  `UnicodeEncodeError` on REST.
"""

from typing import Optional


def bad_text_reason(text: Optional[str]) -> Optional[str]:
    """Why `text` cannot be stored, or None if it can."""
    if not text:
        return None
    if "\x00" in text:
        return "contains a NUL character (U+0000), which cannot be stored"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return ("contains a lone surrogate (U+D800-U+DFFF), "
                "which is not valid Unicode text")
    return None


def _excerpt(text: str, limit: int = 60) -> str:
    shown = text[:limit].encode("unicode_escape").decode("ascii")
    return shown + ("..." if len(text) > limit else "")


def check_text(text: Optional[str], what: str) -> None:
    """Raise ValueError naming `what` and an escaped excerpt if `text` is bad."""
    reason = bad_text_reason(text)
    if reason:
        raise ValueError(f"{what} {reason}: {_excerpt(text)!s}")
