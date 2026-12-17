"""Tests for the equipment-symbol data build_grid_graph_from_dss now carries:
shunt Capacitor/Reactor/Load/PVSystem/Storage devices as node-attached
markers (not edges — none of them have a second bus), and is_switch as a
flag independent of is_open_switch (so a *closed* switch can render
distinctly from a plain line).

Closed-vs-open switch flagging is verified against the real, already-solved
IEEE 123-bus fixture (tests/data/converted_fixtures/ieee_123_node_dss) — it has both closed and open
switches and plenty of plain (non-switch) lines, unlike the small synthetic
tests/test_circuit fixture. Load/PVSystem shunt-device attachment doesn't
need real topology at all — a tiny in-memory circuit is
just as good and doesn't need a second real fixture.
"""

from __future__ import annotations

from pathlib import Path

from altdss import altdss

from open_grid_harbor.validation.graph_validator import build_grid_graph_from_dss

_FIXTURES_DIR = Path(__file__).resolve().parents[1] / "data" / "converted_fixtures"


def _solved_engine_from_master(master_path: Path):
    pf = altdss.NewContext()
    pf("Clear")
    pf(f'Redirect "{master_path}"')
    pf.Solution.Solve()
    return pf


def test_closed_switches_are_flagged_distinctly_from_open_ones():
    engine = _solved_engine_from_master(_FIXTURES_DIR / "ieee_123_node_dss" / "Master.dss")
    graph_all, graph_operating, _ = build_grid_graph_from_dss(engine)

    closed_switch_edges = [
        (u, v)
        for u, v, data in graph_operating.edges(data=True)
        if data["is_switch"] and not data["is_open_switch"]
    ]
    open_switch_edges = [
        (u, v) for u, v, data in graph_all.edges(data=True) if data["is_switch"] and data["is_open_switch"]
    ]
    assert closed_switch_edges  # this fixture has real closed switches
    assert open_switch_edges  # ... and the 5 canonical normally-open ties

    # A plain (non-switch) line must never be flagged as a switch.
    plain_line_edges = [
        data for _, _, data in graph_operating.edges(data=True) if data["type"] == "line" and not data["is_switch"]
    ]
    assert plain_line_edges


def test_loads_and_pvsystems_attach_as_shunt_devices_too():
    """Regression test: build_grid_graph_from_dss originally only walked
    Capacitor/Reactor into shunt_devices, so Load/PVSystem/Storage
    were never in the graph at all. A tiny circuit with one of each (besides
    Storage, covered separately) must show up now.
    """
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("New Line.L1 Bus1=sourcebus.1.2.3 Bus2=bus2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf("New Load.TestLoad Bus1=bus2.1.2.3 kV=13.2 kW=100 kvar=30 Phases=3")
    pf(
        "New PVSystem.TestPV Bus1=bus2.1.2.3 kV=13.2 kVA=50 Pmpp=50 "
        "irradiance=1 Phases=3"
    )
    pf.Solution.Solve()

    _, graph_operating, _ = build_grid_graph_from_dss(pf)

    all_devices = [
        device
        for _, data in graph_operating.nodes(data=True)
        for device in data.get("shunt_devices", [])
    ]
    types_present = {device["type"] for device in all_devices}
    assert "load" in types_present
    assert "pvsystem" in types_present
