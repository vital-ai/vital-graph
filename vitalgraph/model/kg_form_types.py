"""`hasKGFormType` and its values, in one place.

THE ONTOLOGY'S VALUES. `haley-ai-kg` declares `KGFormType` ("the process by
which the kg element was formed") with exactly two individuals,
`KGFormType_DYNAMIC` and `KGFormType_STRUCTURED`. The server never sets either;
a client may, and the entity listing filters on them.

FRAMES ALSO GET TWO COINED VALUES, `KGFormType_Assertion` (a frame nothing
encloses) and `KGFormType_Aspect` (a frame enclosed by an entity or a parent
frame), from the frame create paths (`kg_model_plan.md` §3.2) and the frame
backfill (`scripts/backfill_kg_form_types.py`). They are NOT in the ontology.
Entities get no form type from the server: there is no ontology value for
"entity", and the vitaltype already says it.

`hasKGFormType` IS SINGLE-VALUED, so the backfill only fills a frame that has
none, and never overwrites a client's value.

Lives under `model/` so the client package can use it without importing
`kg_impl`, for the reason `model/server_properties.py` records.
"""
from __future__ import annotations

from typing import List, Optional, Union

HALEY = "http://vital.ai/ontology/haley-ai-kg#"

FORM_TYPE_PROPERTY_URI = f"{HALEY}hasKGFormType"

KGFORMTYPE_ASSERTION = f"{HALEY}KGFormType_Assertion"
KGFORMTYPE_ASPECT = f"{HALEY}KGFormType_Aspect"

# The ontology's own two, accepted as filter aliases so a caller can name them
# without the namespace. Never stamped by the server.
KGFORMTYPE_DYNAMIC = f"{HALEY}KGFormType_DYNAMIC"
KGFORMTYPE_STRUCTURED = f"{HALEY}KGFormType_STRUCTURED"

#: Short label -> full URI, for the `form_type` query parameters.
FORM_TYPE_LABELS = {
    "Assertion": KGFORMTYPE_ASSERTION,
    "Aspect": KGFORMTYPE_ASPECT,
    "DYNAMIC": KGFORMTYPE_DYNAMIC,
    "STRUCTURED": KGFORMTYPE_STRUCTURED,
}


def resolve_form_type(value: Optional[str]) -> Optional[str]:
    """A short label or a full URI -> the full URI. Anything else passes through."""
    if value is None:
        return None
    return FORM_TYPE_LABELS.get(value, value)


def form_type_error(value: Optional[str]) -> Optional[str]:
    """None if `value` (a label or URI) may be used as a filter, else why not.

    The resolved URI is written into SPARQL as `<...>`, so anything that is not
    an RFC 3986 URI (a space, `>`, `{`...) is refused rather than interpolated.
    """
    if value is None:
        return None
    uri = resolve_form_type(value)
    try:
        from vital_ai_vitalsigns.utils.uri_utils import validate_rfc3986
        ok = bool(validate_rfc3986(uri, rule='URI'))
    except Exception:
        ok = False
    if not ok:
        return (f"form_type must be one of {', '.join(FORM_TYPE_LABELS)} "
                f"or a full URI, got {value!r}")
    return None


def resolve_form_types(value: Union[str, List[str], None]):
    """`resolve_form_type` over a single value or a list."""
    if isinstance(value, list):
        return [resolve_form_type(v) for v in value]
    return resolve_form_type(value)


def frame_form_type(enclosed: bool) -> str:
    """The form type a frame's STRUCTURE gives it.

    `enclosed` = the frame is the destination of an `Edge_hasEntityKGFrame` or an
    `Edge_hasKGFrame` in its graph. This is the definition, and what the
    backfill writes. The read side's default for an UNSET frame is a proxy for
    it (`frame_read_default`), which the backfill exists to retire.
    """
    return KGFORMTYPE_ASPECT if enclosed else KGFORMTYPE_ASSERTION


def frame_read_default(has_frame_graph_uri: bool) -> str:
    """What the listings call a frame with NO `hasKGFormType`.

    Mirrors `kgframes_endpoint` and `sync_frame_prop_sort`: no
    `hasFrameGraphURI` -> Assertion, with one -> Aspect. Used by the backfill to
    report how many frames its structural classification MOVES between tabs.
    """
    return KGFORMTYPE_ASPECT if has_frame_graph_uri else KGFORMTYPE_ASSERTION


__all__ = [
    "FORM_TYPE_PROPERTY_URI",
    "KGFORMTYPE_ASSERTION", "KGFORMTYPE_ASPECT",
    "KGFORMTYPE_DYNAMIC", "KGFORMTYPE_STRUCTURED",
    "FORM_TYPE_LABELS", "resolve_form_type", "resolve_form_types", "form_type_error",
    "frame_form_type", "frame_read_default",
]
