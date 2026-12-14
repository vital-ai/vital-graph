#!/usr/bin/env python3
"""
FrameNet KG Types & Prototypes Loader (test data)
=================================================

Builds KG types and KG prototypes from FrameNet 1.7 (~1,221 frames, 11,428 frame
elements) as VitalSigns objects, and loads them through the API: types via
`/objects`, prototypes via `/kgprototypes`. FrameNet is TEST DATA only — a
convenient large, realistic set for the prototype API's scale test (prototype
plan §1.1, phase 4); nothing in the model or API is shaped by it.

Mapping (prototype plan §2):
  frame                -> KGFrameType  + KGFrameProtoType
  frame element (FE)   -> KGSlotType (shared by FE name across frames)
                          + KGSlotProtoType per frame, linked by Edge_hasKGSlotProtoType
  FE coreType Core     -> slot edge hasKGMinCardinality 1; anything else 0
  FE order             -> hasKGSlotRoleSequence (core first, then by FE id)
  FE semType           -> slot value kind (hasKGSlotTypeClassURI): Sentient /
                          physical things -> KGEntitySlot, Time -> KGDateTimeSlot,
                          else KGTextSlot
  frame inheritance    -> Edge_hasSubKGFrameType (type level)
  --entity-protos N    -> N synthetic KGEntityProtoType "scenarios", each linking
                          3-8 frame prototypes (FrameNet has no entities); several
                          per entity type, since prototypes are scenarios

Every URI is deterministic, so re-running is idempotent: types already present
are reported as ALREADY_EXISTS, prototype upserts return NO_OP.

Usage:
    python test_scripts/data/load_framenet_prototypes.py --stats
    python test_scripts/data/load_framenet_prototypes.py --preview Commerce_buy
    python test_scripts/data/load_framenet_prototypes.py --load --space sp_framenet_chk \\
        --graph urn:vitalgraph:framenet:types [--limit 50] [--entity-protos 40]
"""

import argparse
import asyncio
import random
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

BASE = "urn:vitalgraph:framenet"
KG = "http://vital.ai/ontology/haley-ai-kg#"
ENTITY_SEMTYPES = {"Sentient", "Physical_entity", "Physical_object", "Living_thing", "Human",
                   "Artifact", "Container", "Body_part", "Animate_being", "Organization"}


def ensure_framenet():
    """FrameNet via NLTK (downloads framenet_v17 if missing)."""
    import nltk
    try:
        from nltk.corpus import framenet as fn
        fn.frames()
        return fn
    except LookupError:
        nltk.download("framenet_v17")
        from nltk.corpus import framenet as fn
        return fn


def uri(kind: str, name: str) -> str:
    return f"{BASE}:{kind}:{name}"


def slot_class(fe) -> str:
    st = fe.semType.name if getattr(fe, "semType", None) else None
    if st in ENTITY_SEMTYPES:
        return KG + "KGEntitySlot"
    if st == "Time":
        return KG + "KGDateTimeSlot"
    return KG + "KGTextSlot"


def _clip(text: Optional[str], n: int = 400) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def build(fn, limit: Optional[int] = None, entity_protos: int = 0, seed: int = 7):
    """Returns (types, frame_bundles, entity_bundles): VitalSigns objects."""
    from ai_haley_kg_domain.model.KGFrameType import KGFrameType
    from ai_haley_kg_domain.model.KGSlotType import KGSlotType
    from ai_haley_kg_domain.model.KGEntityType import KGEntityType
    from ai_haley_kg_domain.model.KGFrameProtoType import KGFrameProtoType
    from ai_haley_kg_domain.model.KGSlotProtoType import KGSlotProtoType
    from ai_haley_kg_domain.model.KGEntityProtoType import KGEntityProtoType
    from ai_haley_kg_domain.model.Edge_hasKGSlotProtoType import Edge_hasKGSlotProtoType
    from ai_haley_kg_domain.model.Edge_hasKGFrameProtoType import Edge_hasKGFrameProtoType
    from ai_haley_kg_domain.model.Edge_hasSubKGFrameType import Edge_hasSubKGFrameType

    frames = sorted(fn.frames(), key=lambda f: f.ID)
    if limit:
        frames = frames[:limit]
    names = {f.name for f in frames}

    # Slot types, shared by FE name: first definition / semType seen, and usage.
    slot_info: Dict[str, dict] = {}
    for f in frames:
        for fe in f.FE.values():
            si = slot_info.setdefault(fe.name, {"fe": fe, "frames": []})
            si["frames"].append(f.name)

    types = []
    for fe_name, si in sorted(slot_info.items()):
        st = KGSlotType()
        st.URI = uri("slot-type", fe_name)
        st.name = fe_name
        st.kGSlotTypeName = fe_name
        st.kGSlotTypeLabel = fe_name.replace("_", " ")
        st.kGSlotTypeClassURI = slot_class(si["fe"])
        used = si["frames"]
        st.kGraphDescription = _clip(si["fe"].definition) + (
            f" Used in frames: {', '.join(used[:10])}" + (f" and {len(used) - 10} more." if len(used) > 10 else "."))
        types.append(st)

    frame_bundles: Dict[str, List] = {}
    for f in frames:
        core = [fe.name for fe in f.FE.values() if fe.coreType == "Core"]
        ft = KGFrameType()
        ft.URI = uri("frame-type", f.name)
        ft.name = f.name
        ft.kGraphDescription = _clip(f.definition, 800) + (
            f" Core participants: {', '.join(core)}." if core else "")
        ft.kGFrameTypeExternIdentifier = str(f.ID)
        types.append(ft)
        for rel in f.frameRelations:
            if rel.type.name == "Inheritance" and rel.superFrameName == f.name and rel.subFrameName in names:
                e = Edge_hasSubKGFrameType()
                e.URI = uri("frame-type-edge", f"{f.name}__{rel.subFrameName}")
                e.edgeSource = ft.URI
                e.edgeDestination = uri("frame-type", rel.subFrameName)
                types.append(e)

        fp = KGFrameProtoType()
        fp.URI = uri("frame-proto", f.name)
        fp.name = f"{f.name} prototype"
        fp.kGFrameType = ft.URI
        fp.kGFrameTypeExternIdentifier = str(f.ID)
        bundle = [fp]
        fes = sorted(f.FE.values(), key=lambda fe: (fe.coreType != "Core", fe.ID))
        for seq, fe in enumerate(fes, start=1):
            sp = KGSlotProtoType()
            sp.URI = uri("slot-proto", f"{f.name}_{fe.name}")
            sp.kGSlotType = uri("slot-type", fe.name)
            sp.kGSlotTypeExternIdentifier = fe.name
            sp.kGraphDescription = _clip(fe.definition, 240)
            se = Edge_hasKGSlotProtoType()
            se.URI = uri("slot-edge", f"{f.name}_{fe.name}")
            se.edgeSource = fp.URI
            se.edgeDestination = sp.URI
            se.kGSlotRoleSequence = seq
            se.kGMinCardinality = 1 if fe.coreType == "Core" else 0
            se.kGSlotTypeExternIdentifier = fe.name
            bundle += [sp, se]
        frame_bundles[f.name] = bundle

    entity_bundles: Dict[str, List] = {}
    if entity_protos:
        rng = random.Random(seed)
        frame_names = sorted(frame_bundles)
        n_types = max(1, entity_protos // 3)          # ~3 scenarios per entity type
        for t in range(n_types):
            et = KGEntityType()
            et.URI = uri("entity-type", f"scenario-{t}")
            et.name = f"Scenario type {t}"
            et.kGraphDescription = f"Synthetic entity type {t} for the prototype scale test."
            types.append(et)
        for k in range(entity_protos):
            ep = KGEntityProtoType()
            ep.URI = uri("entity-proto", str(k))
            ep.name = f"Scenario {k}"
            ep.kGEntityType = uri("entity-type", f"scenario-{k % n_types}")
            bundle = [ep]
            for i, fname in enumerate(rng.sample(frame_names, rng.randint(3, min(8, len(frame_names))))):
                fe = Edge_hasKGFrameProtoType()
                fe.URI = uri("frame-edge", f"{k}_{fname}")
                fe.edgeSource = ep.URI
                fe.edgeDestination = uri("frame-proto", fname)
                fe.listIndex = i
                fe.kGMinCardinality = 0 if i else 1
                bundle.append(fe)
            entity_bundles[str(k)] = bundle
    return types, frame_bundles, entity_bundles


def stats(types, frame_bundles, entity_bundles) -> Dict[str, int]:
    def count(objs, cls):
        return sum(1 for o in objs if type(o).__name__ == cls)
    protos = [o for b in frame_bundles.values() for o in b] + [o for b in entity_bundles.values() for o in b]
    out = {c: count(types, c) for c in ("KGFrameType", "KGSlotType", "KGEntityType", "Edge_hasSubKGFrameType")}
    out.update({c: count(protos, c) for c in ("KGFrameProtoType", "KGSlotProtoType", "Edge_hasKGSlotProtoType",
                                             "KGEntityProtoType", "Edge_hasKGFrameProtoType")})
    out["total objects"] = len(types) + len(protos)
    return out


async def load(space: str, graph: str, types, frame_bundles, entity_bundles, concurrency: int = 4):
    from dotenv import load_dotenv
    load_dotenv(REPO / ".env")
    from vitalgraph.client.vitalgraph_client import VitalGraphClient
    from vitalgraph.model.spaces_model import Space
    c = VitalGraphClient()
    await c.open()
    if space not in [s.space for s in (await c.spaces.list_spaces()).spaces]:
        await c.spaces.create_space(Space(space=space, space_name=space,
                                          space_description="FrameNet KG types and prototypes (test data)"))
    await c.graphs.create_graph(space, graph)
    t0 = time.monotonic()
    outcomes: Dict[str, int] = {}
    for i in range(0, len(types), 200):
        r = await c.objects.create_objects(space, graph, types[i:i + 200])
        key = str(getattr(r.status, "value", r.status)) if r.status else ("ok" if r.is_success else "error")
        outcomes[f"types:{key}"] = outcomes.get(f"types:{key}", 0) + 1
    t_types = time.monotonic() - t0
    sem = asyncio.Semaphore(concurrency)

    async def upsert(kind, objs):
        async with sem:
            fn = c.kgprototypes.upsert_frame_prototype if kind == "frame" else c.kgprototypes.upsert_entity_prototype
            r = await fn(space, objs, graph_id=graph)
            key = f"{kind}:{r.status.value}"
            outcomes[key] = outcomes.get(key, 0) + 1
            if r.errors:
                print(f"  {kind} {objs[0].URI}: {r.errors[:2]}")

    t1 = time.monotonic()
    await asyncio.gather(*[upsert("frame", b) for b in frame_bundles.values()])
    t_frames = time.monotonic() - t1
    t2 = time.monotonic()
    await asyncio.gather(*[upsert("entity", b) for b in entity_bundles.values()])
    t_entities = time.monotonic() - t2
    await c.close()
    print(f"types {t_types:.0f}s ({len(types)} objects), frame prototypes {t_frames:.0f}s "
          f"({len(frame_bundles)}), entity prototypes {t_entities:.0f}s ({len(entity_bundles)})")
    print("outcomes:", dict(sorted(outcomes.items())))


def preview(fn, frame_name: str):
    types, bundles, _ = build(fn, limit=None)
    b = bundles.get(frame_name)
    if not b:
        print(f"no frame {frame_name}")
        return
    fp = b[0]
    print(f"{fp.URI}  type={fp.kGFrameType}")
    edges = sorted((o for o in b if type(o).__name__ == "Edge_hasKGSlotProtoType"), key=lambda e: int(e.kGSlotRoleSequence))
    cls = {str(t.URI): str(t.kGSlotTypeClassURI).rsplit("#", 1)[-1] for t in types if type(t).__name__ == "KGSlotType"}
    for e in edges:
        sp = next(o for o in b if str(o.URI) == str(e.edgeDestination))
        print(f"  {int(e.kGSlotRoleSequence):>2}. {str(sp.kGSlotType).rsplit(':', 1)[-1]:<22} "
              f"min {int(e.kGMinCardinality)}  {cls.get(str(sp.kGSlotType), '?')}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", "-l", type=int, default=None, help="First N frames (by FrameNet id)")
    ap.add_argument("--entity-protos", type=int, default=0, help="Synthetic entity prototypes (scenarios)")
    ap.add_argument("--stats", "-s", action="store_true")
    ap.add_argument("--preview", "-p", type=str)
    ap.add_argument("--load", action="store_true", help="Load through the API (dev stack by default)")
    ap.add_argument("--space", default="sp_framenet_chk")
    ap.add_argument("--graph", default=f"{BASE}:types")
    ap.add_argument("--concurrency", type=int, default=4)
    a = ap.parse_args()
    from vital_ai_vitalsigns.vitalsigns import VitalSigns
    VitalSigns()
    fn = ensure_framenet()
    if a.preview:
        preview(fn, a.preview)
        return
    types, frames, entities = build(fn, a.limit, a.entity_protos)
    for k, v in stats(types, frames, entities).items():
        print(f"  {k:<24} {v}")
    if a.load:
        asyncio.run(load(a.space, a.graph, types, frames, entities, a.concurrency))


if __name__ == "__main__":
    main()
