"""Tests that powerflow_results.csv (build_powerflow_summary's power_rows)
covers every energized asset, not just the power-delivery elements
(Line/Transformer/Capacitor/Reactor) pf_engine.PDElement alone iterates —
Load, PVSystem, Storage, and the source itself must show up too.

Small synthetic circuits, built inline per test, for each asset type.
"""

from __future__ import annotations

from pathlib import Path

from altdss import altdss

from open_grid_harbor.powerflow import build_powerflow_summary


def test_power_rows_include_load_pvsystem_and_source(tmp_path: Path):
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
    assert pf.Solution.Converged

    summary = build_powerflow_summary(pf, True, tmp_path)

    asset_types = {row["asset_type"] for row in summary.power_rows}
    assert {"Load", "PVSystem", "Source"} <= asset_types

    load_row = next(row for row in summary.power_rows if row["asset_type"] == "Load")
    assert any(load_row[f"p{n}"] is not None for n in (1, 2, 3))
    assert load_row["to_bus"] is None  # single-terminal shunt asset

    pv_row = next(row for row in summary.power_rows if row["asset_type"] == "PVSystem")
    assert any(pv_row[f"p{n}"] is not None for n in (1, 2, 3))

    source_row = next(row for row in summary.power_rows if row["asset_type"] == "Source")
    assert all(source_row[f"p{n}"] is not None for n in (1, 2, 3))
    # Neither Load/PVSystem nor the source has a NormAmps rating (unlike a
    # Line/Transformer/Capacitor/Reactor), so this must be None, not a crash.
    assert load_row["max_rating_amps"] is None
    assert pv_row["max_rating_amps"] is None
    assert source_row["max_rating_amps"] is None


def test_power_rows_include_storage(tmp_path: Path):
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("New Line.L1 Bus1=sourcebus.1.2.3 Bus2=bus2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf(
        "New Storage.TestStorage Bus1=bus2.1.2.3 kV=13.2 kWRated=50 kVA=60 "
        "kWhRated=200 %stored=50 State=IDLING Phases=3"
    )
    pf.Solution.Solve()
    assert pf.Solution.Converged

    summary = build_powerflow_summary(pf, True, tmp_path)

    storage_row = next(row for row in summary.power_rows if row["asset_type"] == "Storage")
    assert storage_row["asset_id"].lower() == "teststorage"
    assert any(storage_row[f"p{n}"] is not None for n in (1, 2, 3))
    assert storage_row["max_rating_amps"] is None


def test_power_rows_skip_a_disabled_vsource_without_crashing(tmp_path: Path):
    """Regression test: a `New Circuit.X` auto-creates a default
    Vsource.source; a model that then disables it in favor of its own real
    source (`Edit VSource.source enabled=N` + a separately-declared real
    Vsource, both left in the compiled model — a real pattern found in an
    externally-converted circuit) used to crash build_powerflow_summary
    entirely: querying .Currents() on a disabled element isn't just
    meaningless, OpenDSS can raise "Access violation ... Inadequate storage
    allotted for circuit element" outright, since a disabled element was
    never part of the solved Y-matrix.
    """
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.realsource Bus1=sourcebus2.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.L1 Bus1=sourcebus2.1.2.3 Bus2=bus2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    summary = build_powerflow_summary(pf, True, tmp_path)

    asset_ids = {row["asset_id"].lower() for row in summary.power_rows}
    assert "realsource" in asset_ids
    assert "source" not in asset_ids

    # Every row traces to "realsource" — the only enabled Vsource — not the
    # disabled default "source", which never becomes a circuit-trace root
    # (see _trace_circuit_ids).
    l1_row = next(row for row in summary.power_rows if row["asset_id"].lower() == "l1")
    assert l1_row["circuit_id"] == "realsource"
    l1_inventory_row = next(row for row in summary.inventory_rows if row["Asset"].lower() == "l1")
    assert l1_inventory_row["circuit_id"] == "realsource"
