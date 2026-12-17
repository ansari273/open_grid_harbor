"""Tests for check_phase_coverage_dss's structured (asset-level) return
shape and _load_phase_requirements_from_dss's per-load (not per-bus)
breakdown — the change that lets powerflow.build_topology_issue_rows
produce a phase_coverage_issues row per actual asset (a specific Line
or Load) instead of a bus-aggregated message string, so the
"warnings" xlsx workbook (see excel_export.write_powerflow_excel_workbooks)
can name exactly the asset a warning named.

Pure graph/dict-level tests — check_phase_coverage_dss only ever touches
its own nx.Graph/list[dict]/set[str] arguments, never a live DSS engine, so
none of this needs a solved circuit. Verified end to end against a real
problem circuit separately (54 topology warnings across loops/isolated
buses/phase coverage, all three row sets populated correctly).
"""

from __future__ import annotations

import networkx as nx

from open_grid_harbor.validation.graph_validator import (
    _load_phase_requirements_from_dss,
    check_phase_coverage_dss,
)


def _load(name: str, bus: str, phases: set[str]) -> dict:
    return {"name": name, "bus": bus, "phases": phases}


def test_line_carrying_an_extra_phase_is_flagged_per_line():
    # check_phase_coverage_dss short-circuits entirely when there are no
    # loads at all (nothing downstream to validate against — pre-existing
    # behavior, unrelated to this change), so a load fully covered by its
    # own supply is included here just to exercise the rest of the check.
    graph = nx.Graph()
    graph.add_edge("src", "mid", type="line", name="L1", phases={"A"})
    graph.add_edge("mid", "end", type="line", name="L2", phases={"A", "B"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("OK_LOAD", "mid", {"A"})], source_buses={"src"}
    )

    assert len(issues) == 1
    issue = issues[0]
    assert issue["issue_type"] == "line_extra_phase"
    assert issue["asset"] == "L2"
    assert issue["asset_type"] == "Line"
    assert issue["bus"] == "end"
    assert issue["phases_problem"] == ["B"]
    assert issue["phases_reference"] == ["A"]
    assert "L2" in issue["message"]


def test_load_missing_a_required_phase_is_flagged_per_load():
    graph = nx.Graph()
    graph.add_edge("src", "bus1", type="line", name="L1", phases={"A"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("LOAD1", "bus1", {"A", "B"})], source_buses={"src"}
    )

    assert len(issues) == 1
    issue = issues[0]
    assert issue["issue_type"] == "load_missing_phase"
    assert issue["asset"] == "LOAD1"
    assert issue["asset_type"] == "Load"
    assert issue["bus"] == "bus1"
    assert issue["phases_problem"] == ["B"]
    assert issue["phases_reference"] == ["A"]


def test_multiple_loads_sharing_one_bus_each_get_their_own_row():
    # Regression case for the bus-aggregated shape this replaced: two loads
    # at the same under-served bus must produce two distinct issues, one
    # per load name, not a single bus-level entry.
    graph = nx.Graph()
    graph.add_edge("src", "bus1", type="line", name="L1", phases={"A"})

    issues = check_phase_coverage_dss(
        graph,
        loads=[
            _load("LOAD1", "bus1", {"A", "B"}),
            _load("LOAD2", "bus1", {"A", "C"}),
        ],
        source_buses={"src"},
    )

    assert {i["asset"] for i in issues} == {"LOAD1", "LOAD2"}
    assert {i["asset_type"] for i in issues} == {"Load"}
    by_asset = {i["asset"]: i for i in issues}
    assert by_asset["LOAD1"]["phases_problem"] == ["B"]
    assert by_asset["LOAD2"]["phases_problem"] == ["C"]


def test_fully_covered_load_raises_no_issue():
    graph = nx.Graph()
    graph.add_edge("src", "bus1", type="line", name="L1", phases={"A", "B", "C"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("LOAD1", "bus1", {"A", "B"})], source_buses={"src"}
    )
    assert issues == []


def test_bus_fed_from_two_directions_with_disjoint_phases_is_not_an_inconsistency():
    # "common" splits into a phase-A-only lateral and a phase-B/C-only
    # lateral, both reconverging at "conv" (mirroring the non-loop pattern
    # in test_radiality.py). A downstream line off "conv" needing all three
    # phases must NOT be flagged just because no *single* upstream asset
    # feeding "conv" carries all three — the bus's energized phases are the
    # union across both directions.
    graph = nx.Graph()
    graph.add_edge("src", "common", type="line", name="trunk", phases={"A", "B", "C"})
    graph.add_edge("common", "left", type="line", name="lateralA", phases={"A"})
    graph.add_edge("left", "conv", type="line", name="lateralA2", phases={"A"})
    graph.add_edge("common", "right", type="line", name="lateralBC", phases={"B", "C"})
    graph.add_edge("right", "conv", type="line", name="lateralBC2", phases={"B", "C"})
    graph.add_edge("conv", "down", type="line", name="downstream", phases={"A", "B", "C"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("LOAD1", "down", {"A", "B", "C"})], source_buses={"src"}
    )

    assert issues == []


def test_a_bus_missing_a_phase_from_every_direction_is_still_flagged():
    # Same converging shape as above, but "conv" only ever receives A and B
    # (no direction ever supplies C) — a downstream line/load needing C
    # must still be flagged, since the bus genuinely lacks it from any
    # source.
    graph = nx.Graph()
    graph.add_edge("src", "common", type="line", name="trunk", phases={"A", "B", "C"})
    graph.add_edge("common", "left", type="line", name="lateralA", phases={"A"})
    graph.add_edge("left", "conv", type="line", name="lateralA2", phases={"A"})
    graph.add_edge("common", "right", type="line", name="lateralB", phases={"B"})
    graph.add_edge("right", "conv", type="line", name="lateralB2", phases={"B"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("LOAD1", "conv", {"A", "B", "C"})], source_buses={"src"}
    )

    assert len(issues) == 1
    assert issues[0]["issue_type"] == "load_missing_phase"
    assert issues[0]["phases_problem"] == ["C"]


def test_transformer_boundary_resets_the_phase_baseline():
    # A transformer secondary legitimately creates/relabels phases (e.g. a
    # single-phase secondary off a multi-phase primary) — no subset
    # constraint should apply across it, unlike a line.
    graph = nx.Graph()
    graph.add_edge("src", "prim", type="line", name="L1", phases={"A"})
    graph.add_edge("prim", "sec", type="transformer", name="XFM1", phases={"A", "B", "C"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("LOAD1", "sec", {"A", "B", "C"})], source_buses={"src"}
    )
    assert issues == []


def test_transformer_secondary_phases_do_not_leak_back_onto_the_primary():
    # A transformer's own reset composition must only propagate forward
    # (primary -> secondary), never backward: the primary bus here is
    # genuinely phase-A-only, and the transformer relabels/creates B and C
    # only on its secondary — a load on the *primary* needing B must still
    # be flagged, not silently treated as covered just because a later
    # (downstream) transformer happens to carry B and C.
    graph = nx.Graph()
    graph.add_edge("src", "prim", type="line", name="L1", phases={"A"})
    graph.add_edge("prim", "sec", type="transformer", name="XFM1", phases={"B", "C"})

    issues = check_phase_coverage_dss(
        graph, loads=[_load("PRIM_LOAD", "prim", {"A", "B"})], source_buses={"src"}
    )

    assert len(issues) == 1
    assert issues[0]["issue_type"] == "load_missing_phase"
    assert issues[0]["asset"] == "PRIM_LOAD"
    assert issues[0]["phases_problem"] == ["B"]


def test_load_phase_requirements_are_per_load_not_per_bus():
    class _FakeLoad:
        Name = ["LOAD1", "LOAD2"]
        Bus1 = ["bus1.1.2", "bus1.1.3"]  # same bus, different phase needs

    class _FakeEngine:
        Load = _FakeLoad()

    loads = _load_phase_requirements_from_dss(_FakeEngine())

    assert len(loads) == 2
    names = {entry["name"] for entry in loads}
    assert names == {"LOAD1", "LOAD2"}
    by_name = {entry["name"]: entry for entry in loads}
    assert by_name["LOAD1"]["bus"] == "bus1"
    assert by_name["LOAD1"]["phases"] == {"A", "B"}
    assert by_name["LOAD2"]["phases"] == {"A", "C"}


def test_load_phase_requirements_empty_when_no_loads():
    class _FakeLoad:
        Name: list[str] = []
        Bus1: list[str] = []

    class _FakeEngine:
        Load = _FakeLoad()

    assert _load_phase_requirements_from_dss(_FakeEngine()) == []
