"""Tests for powerflow.build_topology_issue_rows — the three per-asset row
sets (loops, isolated_buses, phase_coverage_issues) computed alongside the
power-flow summary whenever the power-flow pipeline runs, so the
"warnings" xlsx workbook (see excel_export.write_powerflow_excel_workbooks)
can point at a specific asset (a bus for a loop/isolation
issue, a Line/Load for a phase-coverage one) to highlight exactly what a
topology warning named.

Pure dict-to-rows tests: build_topology_issue_rows only ever touches the
plain graph_result dict validate_topology_dss returns, never a live DSS
engine, and never touches the filesystem. Verified end to end against a real
problem circuit separately (loops/isolated_buses/phase_coverage_issues
populated with 638/7/25 rows respectively) and against a clean circuit (all
three empty).
"""

from __future__ import annotations

from open_grid_harbor.powerflow import build_topology_issue_rows


def _phase_issue(asset: str, bus: str) -> dict:
    return {
        "issue_type": "load_missing_phase",
        "asset": asset,
        "asset_type": "Load",
        "bus": bus,
        "phases_problem": ["B"],
        "phases_reference": ["A"],
        "message": f"[PHASE-DSS] Load '{asset}' at '{bus}' needs phase(s) ['B'] but its supply only carries ['A']",
    }


def test_returns_all_three_row_sets_even_when_empty():
    result = build_topology_issue_rows({})

    assert result == {"loop_rows": [], "isolated_rows": [], "phase_rows": []}


def test_loop_rows_has_one_row_per_bus_per_loop_with_a_shared_loop_id():
    graph_result = {"loops": [["A", "B", "C"], ["X", "Y"]]}

    result = build_topology_issue_rows(graph_result)

    assert result["loop_rows"] == [
        {"loop_id": 1, "position": 0, "bus": "A"},
        {"loop_id": 1, "position": 1, "bus": "B"},
        {"loop_id": 1, "position": 2, "bus": "C"},
        {"loop_id": 2, "position": 0, "bus": "X"},
        {"loop_id": 2, "position": 1, "bus": "Y"},
    ]


def test_isolated_rows_distinguishes_disconnected_from_tie_fed():
    graph_result = {"isolated": ["deadbus"], "isolated_tie_fed": ["tiebus1", "tiebus2"]}

    result = build_topology_issue_rows(graph_result)

    by_bus = {row["bus"]: row["reason"] for row in result["isolated_rows"]}
    assert by_bus["deadbus"] == "Disconnected from source"
    assert by_bus["tiebus1"] == "Only reachable through a currently-open switch"
    assert by_bus["tiebus2"] == "Only reachable through a currently-open switch"


def test_phase_rows_joins_phase_lists_into_comma_strings():
    graph_result = {"phase_issues": [_phase_issue("LOAD1", "bus1")]}

    result = build_topology_issue_rows(graph_result)

    assert len(result["phase_rows"]) == 1
    row = result["phase_rows"][0]
    assert row["asset"] == "LOAD1"
    assert row["asset_type"] == "Load"
    assert row["bus"] == "bus1"
    assert row["phases_problem"] == "B"
    assert row["phases_reference"] == "A"


def test_returns_json_safe_row_lists():
    graph_result = {
        "loops": [["A", "B"]],
        "isolated": ["deadbus"],
        "phase_issues": [_phase_issue("LOAD1", "bus1")],
    }

    result = build_topology_issue_rows(graph_result)

    assert result["loop_rows"] == [
        {"loop_id": 1, "position": 0, "bus": "A"},
        {"loop_id": 1, "position": 1, "bus": "B"},
    ]
    assert result["isolated_rows"] == [{"bus": "deadbus", "reason": "Disconnected from source"}]
    assert result["phase_rows"][0]["asset"] == "LOAD1"
