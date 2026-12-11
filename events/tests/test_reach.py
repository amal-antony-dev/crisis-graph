"""Reachability gate (plan A3) on a synthetic road graph."""

from __future__ import annotations

from crisisgraph_events import reach

OPEN = {"emergency": True, "hgv": True, "motorcar": True}
LANE = {"emergency": True, "hgv": False, "motorcar": True}


def e(sid, a, b, access=OPEN, status="OPEN"):
    return reach.Edge(sid, a, b, {"access": access, "baseline_status": status})


def graph():
    # H -> A -> B (lane: no trucks) -> C ; C -> H back ; A -> D (unsuitable track)
    return [
        e("h-a", "H", "A"), e("a-b", "A", "B", LANE), e("b-c", "B", "C"), e("c-h", "C", "H"),
        e("a-d", "A", "D", status="UNSUITABLE"), e("a-h", "A", "H"),
    ]


def test_access_rules_match_the_solver():
    assert reach.allowed("ambulance", {"access": LANE, "baseline_status": "OPEN"})
    assert not reach.allowed("truck", {"access": LANE, "baseline_status": "OPEN"})
    assert not reach.allowed("ambulance", {"access": OPEN, "baseline_status": "UNSUITABLE"})


def test_forward_and_reverse_reachability_respect_direction_and_closures():
    g = graph()
    assert reach.reachable(g, ["H"], "ambulance", set()) == {"H", "A", "B", "C"}
    assert reach.reachable(g, ["H"], "truck", set()) == {"H", "A"}
    assert reach.reachable(g, ["H"], "ambulance", {"h-a"}) == {"H"}
    # who can drive back to H: C directly, B through C, A directly
    assert reach.reachable(g, ["H"], "ambulance", set(), reverse=True) == {"H", "A", "B", "C"}


def test_gate_counts_servable_and_boat_only_junctions():
    g = graph() + [e("x-y", "X", "Y")]  # an island nobody reaches
    rep = reach.gate(g, {"hub": "H"}, {"hub": {"ambulance": 2, "truck": 1}}, closed={"b-c"},
                     wet_junctions={"B", "C", "X"})
    # with b-c closed an ambulance reaches A and B, and B cannot get back: only H and A serve
    assert rep.servable["ambulance"] == 2
    assert rep.servable_wet["ambulance"] == 0
    assert rep.wet_road_cut == 3
    hubs = {(h.hub, h.asset): h for h in rep.hubs}
    assert hubs[("hub", "ambulance")].reaches == 3 and hubs[("hub", "truck")].reaches == 2


def test_a_hub_without_that_vehicle_type_serves_nothing_for_it():
    rep = reach.gate(graph(), {"hub": "H"}, {"hub": {"ambulance": 1, "truck": 0}}, closed=set(),
                     wet_junctions=set())
    assert rep.servable["truck"] == 0 and rep.servable["ambulance"] == 4
