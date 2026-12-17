"""Tests for excel_export.write_powerflow_excel_workbooks — the on-disk
xlsx deliverable for a power-flow run's row sets (PowerFlowSummary +
summary_rows + build_topology_issue_rows' topology_rows), replacing the
one-CSV-per-result-set output this module superseded.

Pure I/O tests: builds a synthetic PowerFlowSummary/topology_rows dict (no
live DSS engine, no solved circuit needed) and reads back the written
workbooks with openpyxl to check sheet names and cell contents.
"""

from __future__ import annotations

from pathlib import Path

import openpyxl

from open_grid_harbor.excel_export import write_powerflow_excel_workbooks
from open_grid_harbor.powerflow import PowerFlowSummary


def _empty_summary(**overrides) -> PowerFlowSummary:
    base = dict(
        converged=True,
        voltage_rows=[],
        power_rows=[],
        inventory_rows=[],
        load_rows=[],
        pv_rows=[],
        load_mismatch_rows=[],
        pv_mismatch_rows=[],
        zero_kw_load_rows=[],
    )
    base.update(overrides)
    return PowerFlowSummary(**base)


def _sheet_rows(path: Path, sheet_name: str) -> list[tuple]:
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[sheet_name]
    return [tuple(row) for row in ws.iter_rows(values_only=True)]


def test_writes_all_three_workbooks_with_expected_sheet_names(tmp_path: Path):
    write_powerflow_excel_workbooks(tmp_path, [], _empty_summary(), {})

    pf_wb = openpyxl.load_workbook(tmp_path / "power_flow_results.xlsx", read_only=True)
    assert pf_wb.sheetnames == ["summary", "voltage", "powerflow", "loads", "generators"]

    warnings_wb = openpyxl.load_workbook(tmp_path / "warnings.xlsx", read_only=True)
    assert warnings_wb.sheetnames == [
        "load_mismatch",
        "gen_mismatch",
        "loops",
        "isolated_buses",
        "phase_coverage_issues",
        "zero_kw_loads",
    ]

    inventory_wb = openpyxl.load_workbook(tmp_path / "asset_inventory.xlsx", read_only=True)
    assert inventory_wb.sheetnames == ["asset_inventory"]


def test_empty_sheets_still_have_a_header_row(tmp_path: Path):
    write_powerflow_excel_workbooks(tmp_path, [], _empty_summary(), {})

    rows = _sheet_rows(tmp_path / "warnings.xlsx", "zero_kw_loads")
    assert rows == [("converged", "Load", "Bus", "1", "2", "3", "kW", "kvar", "P", "Q")]

    rows = _sheet_rows(tmp_path / "warnings.xlsx", "loops")
    assert rows == [("loop_id", "position", "bus")]


def test_zero_kw_loads_sheet_carries_the_flagged_load_rows(tmp_path: Path):
    zero_kw_row = {
        "converged": True,
        "Load": "load_1",
        "Bus": "bus_1",
        "1": 1,
        "2": 0,
        "3": 0,
        "kW": 0.0,
        "kvar": 0.0,
        "P": 0.0,
        "Q": 0.0,
    }
    summary = _empty_summary(zero_kw_load_rows=[zero_kw_row])

    write_powerflow_excel_workbooks(tmp_path, [], summary, {})

    rows = _sheet_rows(tmp_path / "warnings.xlsx", "zero_kw_loads")
    assert rows[0] == tuple(zero_kw_row.keys())
    assert rows[1] == tuple(zero_kw_row.values())


def test_topology_rows_land_in_the_expected_warnings_sheets(tmp_path: Path):
    topology_rows = {
        "loop_rows": [{"loop_id": 1, "position": 0, "bus": "A"}],
        "isolated_rows": [{"bus": "deadbus", "reason": "Disconnected from source"}],
        "phase_rows": [],
    }

    write_powerflow_excel_workbooks(tmp_path, [], _empty_summary(), topology_rows)

    assert _sheet_rows(tmp_path / "warnings.xlsx", "loops")[1] == (1, 0, "A")
    assert _sheet_rows(tmp_path / "warnings.xlsx", "isolated_buses")[1] == (
        "deadbus",
        "Disconnected from source",
    )


def test_summary_rows_land_in_the_summary_sheet(tmp_path: Path):
    summary_rows = [{"circuit_id": "source", "converged": True, "total_kW": -2234.0}]

    write_powerflow_excel_workbooks(tmp_path, summary_rows, _empty_summary(), {})

    rows = _sheet_rows(tmp_path / "power_flow_results.xlsx", "summary")
    assert rows[0] == ("circuit_id", "converged", "total_kW")
    assert rows[1] == ("source", True, -2234.0)
