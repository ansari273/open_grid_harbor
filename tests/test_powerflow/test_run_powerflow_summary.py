"""Tests for open_grid_harbor.powerflow.run_powerflow_summary.

Exercises it against the tests/test_circuit fixture (a small, real, solvable
DSS circuit already used by tests/test_opendss) to confirm the JSON-safe
row conversion actually works end to end: no NaN/Infinity tokens (invalid
JSON — see PowerFlowSummary's docstring) and no leftover numpy scalar types
leaking into the rows.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from open_grid_harbor.powerflow import PowerFlowSummary, run_powerflow_summary

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "test_circuit"


@pytest.fixture
def circuit_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "circuit"
    shutil.copytree(FIXTURE_DIR, dest)
    return dest


def test_missing_master_dss_returns_empty_summary(tmp_path: Path):
    summary = run_powerflow_summary(tmp_path)
    assert summary == PowerFlowSummary(
        converged=False,
        voltage_rows=[],
        power_rows=[],
        inventory_rows=[],
        load_rows=[],
        pv_rows=[],
        load_mismatch_rows=[],
        pv_mismatch_rows=[],
        zero_kw_load_rows=[],
    )


def test_solves_circuit_and_returns_json_safe_rows(circuit_copy: Path):
    summary = run_powerflow_summary(circuit_copy)

    assert summary.converged is True
    assert summary.voltage_rows
    assert summary.power_rows
    assert summary.inventory_rows

    # Every row must round-trip through json.dumps/json.loads without
    # producing NaN/Infinity tokens — invalid JSON, unparseable by the
    # browser's JSON.parse — and without leftover numpy scalar types
    # (which json.dumps would reject outright with a TypeError).
    payload = json.dumps(
        {
            "voltage": summary.voltage_rows,
            "power": summary.power_rows,
            "inventory": summary.inventory_rows,
        }
    )
    assert "NaN" not in payload
    assert "Infinity" not in payload
    json.loads(payload)

    bus_names = {row["Bus"] for row in summary.voltage_rows}
    assert {"bus_1", "bus_2"} <= bus_names
    # This fixture's only source is "Edit Vsource.source ..." on the
    # default Vsource `New Circuit` creates, so every bus traces to it.
    assert {row["circuit_id"] for row in summary.voltage_rows} == {"source"}

    asset_ids = {row["asset_id"] for row in summary.power_rows}
    assert {"line_1", "line_2"} <= asset_ids

    inventory_assets = {row["Asset"] for row in summary.inventory_rows}
    assert {"line_1", "line_2"} <= inventory_assets

    # run_powerflow_summary/build_powerflow_summary are pure computation —
    # no file writing (that's excel_export.write_powerflow_excel_workbooks'
    # job, called from pipeline.run_powerflow_pipeline instead), so nothing
    # is written to circuit_copy here.


def test_voltage_rows_use_native_python_types(circuit_copy: Path):
    # Checks every row rather than assuming a specific bus (e.g. "bus_1")
    # has non-null vmin_pu/vmax_pu — those are legitimately None when no
    # phase/line-line slot is available (powerflow.py's _closest_to_1pu).
    # Uses `type(x) is float` rather than `isinstance` since numpy's
    # float64 subclasses Python's float and would pass an isinstance check
    # even if _json_safe failed to convert it.
    summary = run_powerflow_summary(circuit_copy)
    assert summary.voltage_rows

    for row in summary.voltage_rows:
        assert isinstance(row["converged"], bool)
        assert type(row["Bus"]) is str
        for key in ("base_kv", "vmin_pu", "vmax_pu", "vph1_abs", "vph2_abs", "vph3_abs"):
            value = row[key]
            assert value is None or type(value) is float, (
                f"{key} on Bus {row['Bus']!r} leaked a non-native type: {value!r} ({type(value)})"
            )


def test_zero_kw_load_rows_only_flags_loads_with_zero_rated_kw(tmp_path: Path):
    # build_powerflow_summary's zero_kw filter must key off the Load's rated
    # (nameplate) kW, not solved power — a synthetic circuit with one 0kW
    # load and one normally-rated load, both solved, is the only way to
    # prove the filter actually distinguishes them rather than e.g.
    # (wrongly) flagging every load in an unconverged/zero-flow circuit.
    from altdss import altdss

    from open_grid_harbor.powerflow import build_powerflow_summary

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=12.47 pu=1.0 phases=3 bus1=sourcebus")
    pf("New Load.zeroload Bus1=sourcebus.1.2.3 Phases=3 kV=12.47 kW=0 kvar=0 Model=1")
    pf("New Load.normalload Bus1=sourcebus.1.2.3 Phases=3 kV=12.47 kW=50 kvar=20 Model=1")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    summary = build_powerflow_summary(pf, pf.Solution.Converged, tmp_path)

    assert {row["Load"] for row in summary.load_rows} == {"zeroload", "normalload"}
    assert [row["Load"] for row in summary.zero_kw_load_rows] == ["zeroload"]
