"""A small, hand-built KG prototype set (prototype plan phase 2 fixtures).

One entity prototype ("Recipe") with three frame prototypes stored OUT of order
(list indexes 2, 0, 1), a slot type shared by two frames, a slot type that lives
in ANOTHER graph (referenced by URI only), cardinalities, a semantic role,
participation, allowed entity types / values, constraints JSON, and the entity
type's documentation (type --Edge_hasKGEdge--> KGDocument).

`build_objects()` returns VitalSigns GraphObjects — written through `/objects`
by the end-to-end test, and turned into triples by the unit tests.
"""
from __future__ import annotations

from typing import List

P = "urn:test:proto:"
GRAPH = "urn:test:proto:types"
FOREIGN_SLOT_TYPE = "urn:test:elsewhere:slot-type:location"   # not in GRAPH

ENTITY_PROTO = P + "ep:recipe"
ENTITY_TYPE = P + "et:recipe"
FRAMES = {   # frame proto -> (frame type, list index on the entity edge, min, max)
    P + "fp:steps": (P + "ft:steps", 2, 1, None),
    P + "fp:ingredients": (P + "ft:ingredients", 0, 1, 1),
    P + "fp:origin": (P + "ft:origin", 1, 0, 1),
}
EXPECTED_FRAME_ORDER = [P + "fp:ingredients", P + "fp:origin", P + "fp:steps"]

KG = "http://vital.ai/ontology/haley-ai-kg#"
TEXT_SLOT = KG + "KGTextSlot"
ENTITY_SLOT = KG + "KGEntitySlot"
CHOICE_SLOT = KG + "KGChoiceSlot"


def build_objects() -> List:
    from ai_haley_kg_domain.model.KGEntityProtoType import KGEntityProtoType
    from ai_haley_kg_domain.model.KGFrameProtoType import KGFrameProtoType
    from ai_haley_kg_domain.model.KGSlotProtoType import KGSlotProtoType
    from ai_haley_kg_domain.model.KGEntityType import KGEntityType
    from ai_haley_kg_domain.model.KGFrameType import KGFrameType
    from ai_haley_kg_domain.model.KGSlotType import KGSlotType
    from ai_haley_kg_domain.model.KGDocument import KGDocument
    from ai_haley_kg_domain.model.Edge_hasKGFrameProtoType import Edge_hasKGFrameProtoType
    from ai_haley_kg_domain.model.Edge_hasKGSlotProtoType import Edge_hasKGSlotProtoType
    from ai_haley_kg_domain.model.Edge_hasKGEdge import Edge_hasKGEdge

    objs = []

    def slot_type(key, name, cls):
        st = KGSlotType()
        st.URI = P + "st:" + key
        st.name = name
        st.kGSlotTypeName = name
        st.kGSlotTypeLabel = name.title()
        st.kGSlotTypeClassURI = cls
        objs.append(st)
        return st.URI

    st_text = slot_type("text", "text", TEXT_SLOT)            # shared by two frames
    st_qty = slot_type("quantity", "quantity", TEXT_SLOT)
    st_cook = slot_type("cook", "cook", ENTITY_SLOT)
    st_unit = slot_type("unit", "unit", CHOICE_SLOT)

    et = KGEntityType()
    et.URI = ENTITY_TYPE
    et.name = "Recipe"
    et.kGraphDescription = "A dish and how to make it"
    objs.append(et)
    doc = KGDocument()
    doc.URI = P + "doc:recipe-guide"
    doc.kGDocumentContent = "# Recipe\nIngredients with quantities, then numbered steps."
    objs.append(doc)
    de = Edge_hasKGEdge()
    de.URI = P + "edge:recipe-guide"
    de.edgeSource = ENTITY_TYPE
    de.edgeDestination = doc.URI
    objs.append(de)

    ep = KGEntityProtoType()
    ep.URI = ENTITY_PROTO
    ep.name = "Recipe prototype"
    ep.kGEntityType = ENTITY_TYPE
    ep.kGVersion = "3"
    objs.append(ep)

    # slots per frame: (key, slot type, sequence, min, max, extras)
    slots = {
        P + "fp:ingredients": [
            ("ing-qty", st_qty, 2, 1, 1, {}),
            ("ing-text", st_text, 1, 1, None, {"notes": "main ingredients, not garnish"}),
            ("ing-unit", st_unit, 3, 0, 1, {"allowed_values": ["g", "ml", "cup"]}),
        ],
        P + "fp:origin": [
            ("origin-cook", st_cook, 1, 0, 1, {"allowed_entity_types": [P + "et:person", P + "et:org"],
                                               "participation": KG + "KGParticipationType_SOURCE",
                                               "role": P + "role:author"}),
            ("origin-place", FOREIGN_SLOT_TYPE, 2, 0, 1, {"constraints": '{"maxLength": 80}'}),
        ],
        P + "fp:steps": [
            ("steps-text", st_text, 1, 1, None, {}),
        ],
    }
    for fp_uri, (ft_uri, list_index, fmin, fmax) in FRAMES.items():
        ft = KGFrameType()
        ft.URI = ft_uri
        ft.name = fp_uri.rsplit(":", 1)[-1].title()
        objs.append(ft)
        fp = KGFrameProtoType()
        fp.URI = fp_uri
        fp.kGFrameType = ft_uri
        objs.append(fp)
        fe = Edge_hasKGFrameProtoType()
        fe.URI = P + "fe:" + fp_uri.rsplit(":", 1)[-1]
        fe.edgeSource = ENTITY_PROTO
        fe.edgeDestination = fp_uri
        fe.listIndex = list_index
        fe.kGMinCardinality = fmin
        if fmax is not None:
            fe.kGMaxCardinality = fmax
        objs.append(fe)
        for key, st_uri, seq, smin, smax, extra in slots[fp_uri]:
            sp = KGSlotProtoType()
            sp.URI = P + "sp:" + key
            sp.kGSlotType = st_uri
            if "notes" in extra:
                sp.kGraphDescription = extra["notes"]
            objs.append(sp)
            se = Edge_hasKGSlotProtoType()
            se.URI = P + "se:" + key
            se.edgeSource = fp_uri
            se.edgeDestination = sp.URI
            se.kGSlotRoleSequence = seq
            se.kGMinCardinality = smin
            if smax is not None:
                se.kGMaxCardinality = smax
            if "role" in extra:
                se.kGSlotRoleType = extra["role"]
            if "participation" in extra:
                se.kGParticipationType = extra["participation"]
            if "allowed_entity_types" in extra:
                se.kGAllowedEntityTypes = extra["allowed_entity_types"]
            if "allowed_values" in extra:
                se.kGAllowedValues = extra["allowed_values"]
            if "constraints" in extra:
                se.kGJSON = extra["constraints"]
            objs.append(se)
    return objs
