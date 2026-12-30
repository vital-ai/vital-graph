"""The pure halves of the new-subject sync path (write-perf plan P1.1).

`edge_rows_from_quads` builds edge rows from a write's own quads for subjects
new to the space; `_climb_new_edges` is `_frame_roots`' climb over those rows.
The database halves are pinned by
`tests/integration/test_new_subject_syncs_match_a_rebuild.py`.
"""

import uuid

from vitalgraph.db.sparql_sql.sync_edge_table import (
    _EDGE_DST_UUID, _EDGE_SRC_UUID, _VITALTYPE_UUID, edge_rows_from_quads)
from vitalgraph.db.sparql_sql.sync_entity_slot_sort import (
    _ENTITY_FRAME_EDGE, _SLOT_EDGE, MAX_FRAME_DEPTH, _climb_new_edges, _seedable_roots)


def _u(n):
    return uuid.UUID(int=n)


G, G2 = _u(1000), _u(1001)
OTHER_P = _u(999)


def test_an_edge_needs_both_a_source_and_a_destination():
    e1, e2, a, b, t = _u(1), _u(2), _u(10), _u(11), _u(50)
    quads = [
        (e1, _EDGE_SRC_UUID, a, G), (e1, _EDGE_DST_UUID, b, G), (e1, _VITALTYPE_UUID, t, G),
        (e2, _EDGE_SRC_UUID, a, G),            # no destination: not an edge row
        (a, OTHER_P, b, G),
    ]
    assert edge_rows_from_quads(quads, {e1, e2, a}) == [(e1, a, b, G, t)]


def test_only_the_given_subjects_are_built():
    e1, a, b = _u(1), _u(10), _u(11)
    quads = [(e1, _EDGE_SRC_UUID, a, G), (e1, _EDGE_DST_UUID, b, G)]
    assert edge_rows_from_quads(quads, set()) == []
    assert edge_rows_from_quads(quads, {e1}) == [(e1, a, b, G, None)]


def test_one_row_per_graph_and_sorted_by_key():
    e1, e0, a, b = _u(5), _u(3), _u(10), _u(11)
    quads = [
        (e1, _EDGE_SRC_UUID, a, G2), (e1, _EDGE_DST_UUID, b, G2),
        (e1, _EDGE_SRC_UUID, a, G), (e1, _EDGE_DST_UUID, b, G),
        (e0, _EDGE_SRC_UUID, b, G), (e0, _EDGE_DST_UUID, a, G),
    ]
    rows = edge_rows_from_quads(quads, {e0, e1})
    assert [(r[0], r[3]) for r in rows] == [(e0, G), (e1, G), (e1, G2)]


def test_a_malformed_edge_gets_the_smallest_of_each():
    e1, a1, a2, b1, b2 = _u(1), _u(20), _u(10), _u(31), _u(30)
    quads = [(e1, _EDGE_SRC_UUID, a1, G), (e1, _EDGE_SRC_UUID, a2, G),
             (e1, _EDGE_DST_UUID, b1, G), (e1, _EDGE_DST_UUID, b2, G)]
    assert edge_rows_from_quads(quads, {e1}) == [(e1, a2, b2, G, None)]


def test_the_climb_goes_up_from_destination_to_source():
    # entity -> frame -> child frame -> slot
    ent, fr, child, slot = _u(1), _u(2), _u(3), _u(4)
    edges = [(_u(11), ent, fr, G, None), (_u(12), fr, child, G, None),
             (_u(13), child, slot, G, None)]
    assert _climb_new_edges({slot}, edges) == {slot, child, fr, ent}
    assert _climb_new_edges({fr}, edges) == {fr, ent}


def test_the_climb_stops_at_the_frame_depth():
    chain = [_u(i) for i in range(MAX_FRAME_DEPTH + 3)]
    edges = [(_u(100 + i), chain[i], chain[i + 1], G, None) for i in range(len(chain) - 1)]
    reached = _climb_new_edges({chain[-1]}, edges)
    assert reached == set(chain[-1 - MAX_FRAME_DEPTH:])


def test_the_climb_terminates_on_a_cycle():
    a, b = _u(1), _u(2)
    edges = [(_u(10), a, b, G, None), (_u(11), b, a, G, None)]
    assert _climb_new_edges({a}, edges) == {a, b}


def test_only_new_entity_frame_sources_seed_the_walk():
    """A new node seeds the walk only as the source of a new entity->frame edge;
    a node that is not new keeps its place whatever it is (its stored edges are
    unknown here)."""
    ent, frame, slot, ef, se, old = _u(10), _u(11), _u(12), _u(1), _u(2), _u(20)
    new = {ent, frame, slot, ef, se}
    edges = [(ef, ent, frame, G, _ENTITY_FRAME_EDGE), (se, frame, slot, G, _SLOT_EDGE)]
    roots = [ent, frame, slot, ef, se, old]
    assert _seedable_roots(roots, new, edges) == [ent, old]


def test_an_entity_frame_edge_onto_an_old_frame_still_seeds_its_new_source():
    ent, old_frame, ef = _u(10), _u(30), _u(1)
    edges = [(ef, ent, old_frame, G, _ENTITY_FRAME_EDGE)]
    assert _seedable_roots([ent, ef, old_frame], {ent, ef}, edges) == [ent, old_frame]
