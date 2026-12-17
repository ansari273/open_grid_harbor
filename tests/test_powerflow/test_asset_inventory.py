"""Tests for asset_inventory.csv's row builder, build_asset_inventory.

asset_inventory.csv is a static nameplate/configuration inventory (one row
per asset, same Asset/Type/From/To lead-in as powerflow_results.csv) where
every value comes directly from the
loaded altdss object, no solved power-flow results involved, so these tests
use tiny in-memory circuits with no Solve step (same pattern as
test_regulator_asset_type.py).

Circuit topology (see _build_circuit):

    sourcebus (wye, source) ── PlainXfmr (wye -> delta) ── bus2 (delta)
        │                                                    │
        └── RegXfmr/regulator (pass-through) ── bus3 (wye)   ├── PlainLine ── bus4 (delta)
                │                                             │      │
                └── WyeTap (1-phase) ── bus3tap (wye)         │      ├── FuseLine (1-phase) ── bus5 (delta)
                                                                │      ├── TestLoad/TestPV/TestStorage (delta)
                                                                ├── FixedCap/SwitchedCap/TestReactor (own Conn=wye)

PlainXfmr's delta secondary means every downstream bus/asset that has no
reliable Conn of its own (PVSystem, Storage, Regulator, the Line family)
traces to "delta" — except bus3, reached only through the regulator, which
doesn't change the connection, so it stays "wye" like the source. This is
what exercises both branches of the base_kv line-line/line-neutral rule:
3-phase or delta always line-line; only single-phase-and-wye is
line-neutral (bus3tap, off the wye tap, vs. FuseLine, single-phase but on
the delta side).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from altdss import altdss

from open_grid_harbor.powerflow import (
    _length_ft_m,
    _phase_aware_base_kv,
    _r2,
    build_asset_inventory,
    line_device_types,
    regulator_transformer_names,
)


def _build_circuit(tmp_path: Path):
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.02 phases=3 bus1=sourcebus")

    # Plain (non-regulator) two-winding transformer, wye primary -> delta
    # secondary — everything downstream that can't determine its own
    # connection should trace to "delta" from here on.
    pf(
        "New Transformer.PlainXfmr Phases=3 Windings=2 Conns=(wye,delta) "
        "Buses=(sourcebus, bus2) kVs=[13.2,4.16] kVAs=[500,500]"
    )

    # Regulator: a transformer with a RegControl referencing it. Regulators
    # don't change connection type, so bus3 stays "wye" like the source,
    # not whatever RegXfmr's own (placeholder) Conns_str says.
    pf(
        "New Transformer.RegXfmr Phases=1 Windings=2 Conns=(wye,wye) "
        "Buses=(sourcebus.1, bus3.1) kVs=[7.62,7.62] kVAs=[762,762]"
    )
    pf(
        "New RegControl.RegCtrl Transformer=RegXfmr Winding=2 "
        "VReg=123 Band=2 TapNum=16 Bus=bus3.1"
    )
    # Single-phase tap off the regulator's (wye) secondary — the only
    # asset in this circuit that should read a line-to-neutral base_kv.
    pf("New Line.WyeTap Phases=1 Bus1=bus3.1 Bus2=bus3tap.1 Length=1 Units=ft NormAmps=50")

    # Plain 3-phase line, entirely on the delta side.
    pf(
        "New Line.PlainLine Bus1=bus2.1.2.3 Bus2=bus4.1.2.3 "
        "Length=500 Units=ft NormAmps=300 EmergAmps=400"
    )

    # Switch=True line, single-phase, still on the delta side — declared in
    # Fuses.dss so line_device_types maps it to "Fuse". Opened, to exercise
    # the Open status path, and used to regression-test that "single-phase"
    # alone isn't enough to get a line-to-neutral base_kv — it also has to
    # be wye-connected, which this (traced-delta) one isn't.
    pf(
        "New Line.FuseLine Phases=1 Switch=True Bus1=bus4.1 Bus2=bus5.1 "
        "Length=0.001 Units=ft NormAmps=25"
    )
    pf("Open Line.FuseLine")
    (tmp_path / "Fuses.dss").write_text(
        "new Line.FuseLine Switch=True Bus1=bus4.1 Bus2=bus5.1\n", encoding="utf-8"
    )

    # Fixed capacitor (no CapControl) — own Conn=wye, which is real
    # equipment data the writer sets explicitly, so it's used as-is (not
    # traced) even though it sits on the traced-delta side of the circuit.
    pf("New Capacitor.FixedCap Bus1=bus2 kvar=300 kv=4.16 Conn=wye Phases=3")

    # Switchable capacitor, monitored via the plain line.
    pf("New Capacitor.SwitchedCap Bus1=bus4 kvar=150 kv=4.16 Conn=wye Phases=3")
    pf(
        "New CapControl.CapCtrl Capacitor=SwitchedCap Element=Line.PlainLine "
        "Terminal=1 Type=Voltage OnSetting=115 OffSetting=126"
    )

    # Reactor — own Conn=wye, same reasoning as FixedCap.
    pf("New Reactor.TestReactor Bus1=bus2 kvar=100 kv=4.16 Conn=wye Phases=3")

    # Load (own Conn=delta, real equipment data), PVSystem, Storage (writer
    # never sets Conn for these two — traced instead).
    pf("New Load.TestLoad Bus1=bus4.1.2.3 kW=50 kvar=20 kV=4.16 Conn=delta Phases=3")
    pf("New PVSystem.TestPV Bus1=bus4.1.2.3 kVA=30 Pmpp=25 Phases=3 kV=4.16")
    pf("New Storage.TestStorage Bus1=bus4.1.2.3 kVA=40 kWRated=35 Phases=3 kV=4.16")

    # Matches the real writer's Master.dss (Set Voltagebases + CalcVoltageBases)
    # — required for Bus.kVBase() to resolve to anything but 0/unset.
    pf("Set Voltagebases=[13.2,4.16]")
    pf("CalcVoltageBases")

    return pf


def _rows_by_name(pf, tmp_path: Path) -> dict[str, dict]:
    reg_xfmr_names = regulator_transformer_names(pf)
    line_devices = line_device_types(tmp_path)
    rows = build_asset_inventory(pf, tmp_path, reg_xfmr_names, line_devices)
    return {row["Asset"].lower(): row for row in rows}


# ─── pure helpers ────────────────────────────────────────────────────────


def test_r2_rounds_to_two_decimals_and_passes_through_none():
    assert _r2(11.456789) == 11.46
    assert _r2(300) == 300.0
    assert _r2(None) is None


def test_length_ft_m_converts_between_units():
    assert _length_ft_m(500.0, "ft") == "500.00/152.40"
    assert _length_ft_m(1.0, "km") == "3280.84/1000.00"
    assert _length_ft_m(None, "ft") is None
    assert _length_ft_m(500.0, None) is None
    assert _length_ft_m(500.0, "bogus") is None


def test_phase_aware_base_kv_only_exempts_single_phase_wye():
    ln = 2.4
    ll = round(ln * 3**0.5, 2)
    # 3-phase always line-line, regardless of connection.
    assert _phase_aware_base_kv(ln, 3, "wye") == ll
    assert _phase_aware_base_kv(ln, 3, "delta") == ll
    # 1-phase delta (or unknown) also stays line-line.
    assert _phase_aware_base_kv(ln, 1, "delta") == ll
    # Only 1-phase AND wye drops to line-to-neutral.
    assert _phase_aware_base_kv(ln, 1, "wye") == round(ln, 2)
    assert _phase_aware_base_kv(None, 1, "wye") is None


def test_phase_aware_base_kv_rounds_to_two_decimals():
    assert _phase_aware_base_kv(7.62102355330306, 1, "wye") == 7.62


# ─── build_asset_inventory integration ──────────────────────────────────


def test_plain_transformer_row(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["plainxfmr"]
    assert row["Type"] == "Transformer"
    assert row["connection"] == "wye/delta"
    assert row["kva_rating"] == pytest.approx(500.0)
    assert row["base_kv"] == "13.20/4.16"
    assert row["min_voltage"] is None
    assert row["max_voltage"] is None
    assert row["status"] == "Connected"


def test_regulator_row_traces_connection_instead_of_using_own_conns(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["regxfmr"]
    assert row["Type"] == "Regulator"
    assert row["Phasing"] == "A"
    assert row["base_kv"] == "7.62/7.62"
    assert row["min_voltage"] == pytest.approx(122.0)
    assert row["max_voltage"] == pytest.approx(124.0)
    # A regulator doesn't change the feeder's delta/wye topology, so this
    # is the traced upstream (source) connection, "wye" — not derived from
    # RegXfmr's own (placeholder) Conns_str.
    assert row["connection"] == "wye"


def test_wye_tap_line_reports_line_to_neutral_base_kv(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["wyetap"]
    assert row["Type"] == "Line"
    assert row["connection"] == "wye"
    # Single-phase and traced-wye (through the regulator, from the source)
    # — the one case in this circuit that should read line-to-neutral.
    assert row["base_kv"] == 7.62


def test_plain_line_row_reports_length_ft_m_and_traced_delta_connection(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["plainline"]
    assert row["Type"] == "Line"
    assert row["Phasing"] == "A,B,C"
    assert row["length(ft/m)"] == "500.00/152.40"
    assert row["amp_rating"] == pytest.approx(300.0)
    assert row["status"] == "Connected"
    # Traced from PlainXfmr's delta secondary.
    assert row["connection"] == "delta"
    assert row["base_kv"] == pytest.approx(4.16)


def test_fuse_line_row_reports_fuse_type_open_status_and_line_line_base_kv(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["fuseline"]
    assert row["Type"] == "Fuse"
    assert row["status"] == "Open"
    assert row["amp_rating"] == pytest.approx(25.0)
    # Single-phase, but traced-delta (not wye) — regression test for the
    # bug where "single-phase" alone was treated as enough for
    # line-to-neutral without also checking the connection is wye.
    assert row["connection"] == "delta"
    assert row["base_kv"] == pytest.approx(4.16)


def test_fixed_capacitor_row(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["fixedcap"]
    assert row["Type"] == "Capacitor"
    assert row["connection"] == "wye"
    assert row["kvar_rating"] == pytest.approx(300.0)
    # An ideal capacitor bank has no real power, so kva_rating is
    # numerically the same as its total kvar rating.
    assert row["kva_rating"] == pytest.approx(300.0)
    assert row["amp_rating"] is not None
    assert row["amp_rating"] == round(row["amp_rating"], 2)
    # 3-phase, so line-line regardless of its own wye connection.
    assert row["base_kv"] == pytest.approx(4.16)
    assert row["min_voltage"] is None
    assert row["max_voltage"] is None


def test_switched_capacitor_row_reports_on_off_settings(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["switchedcap"]
    assert row["kvar_rating"] == pytest.approx(150.0)
    assert row["min_voltage"] == pytest.approx(115.0)
    assert row["max_voltage"] == pytest.approx(126.0)


def test_reactor_row(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["testreactor"]
    assert row["Type"] == "Reactor"
    assert row["connection"] == "wye"
    assert row["kvar_rating"] == pytest.approx(100.0)
    assert row["amp_rating"] is not None
    assert row["amp_rating"] == round(row["amp_rating"], 2)
    assert row["base_kv"] == pytest.approx(4.16)


def test_load_row_uses_own_conn_and_line_line_base_kv(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["testload"]
    assert row["Type"] == "Load"
    assert row["connection"] == "delta"
    assert row["kw_rating"] == pytest.approx(50.0)
    assert row["kvar_rating"] == pytest.approx(20.0)
    # sqrt(50^2 + 20^2), not TestLoad's own (here, coincidentally already
    # correct) Load.kVA — see test_load_row_kva_rating_is_derived_not_read
    # for the case where those two actually diverge.
    assert row["kva_rating"] == pytest.approx(round((50.0**2 + 20.0**2) ** 0.5, 2))
    assert row["base_kv"] == pytest.approx(4.16)


def test_load_row_kva_rating_is_derived_not_read(tmp_path: Path):
    """A Load's own OpenDSS kVA property is a separate nameplate field that
    doesn't track kW/kvar once a load is scaled via Status=Variable +
    AllocationFactor (a standard EPRI-circuit load-allocation technique,
    driving kW/kvar up from a small nominal placeholder toward the real
    value while leaving kVA frozen at that original nominal figure) —
    reproduces this directly (verified against a real EPRI ckt7-derived
    circuit where this left Load.kVA at 0.0001 while kW/kvar were the real,
    much larger allocated values). kva_rating must come from kW/kvar
    (always self-consistent, whichever of the two was the load's own
    original spec), never from the Load's own kVA property directly.
    """
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.kvatest basekv=4.16 pu=1.0 phases=3 bus1=sourcebus")
    pf(
        "New Line.LKVA Bus1=sourcebus.1 Bus2=loadbuskva.1 Phases=1 Length=1 "
        "Units=ft R1=0.01 X1=0.01 NormAmps=300"
    )
    pf(
        "New Load.TestAllocLoad Bus1=loadbuskva.1 kV=0.24 kW=0.0001 pf=0.9 "
        "status=variable Class=1 conn=wye xfkVA=7.5"
    )
    pf("Load.TestAllocLoad.AllocationFactor=0.38188")
    pf("set algorithm=normal")
    pf("set loadmodel=allocated")

    reg_xfmr_names = regulator_transformer_names(pf)
    line_devices = line_device_types(tmp_path)
    rows = {
        row["Asset"].lower(): row
        for row in build_asset_inventory(pf, tmp_path, reg_xfmr_names, line_devices)
    }
    row = rows["testallocload"]

    live = next(a for a in pf.Load if a.Name.lower() == "testallocload")
    assert live.kVA == pytest.approx(0.0001)  # confirms the stale-property premise
    assert row["kw_rating"] == pytest.approx(live.kW)
    assert row["kvar_rating"] == pytest.approx(live.kvar)
    assert row["kva_rating"] == pytest.approx(round((live.kW**2 + live.kvar**2) ** 0.5, 2))
    assert row["kva_rating"] != pytest.approx(live.kVA)


def test_pvsystem_row_traces_connection_and_base_kv(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["testpv"]
    assert row["Type"] == "PVSystem"
    assert row["kw_rating"] == pytest.approx(25.0)
    assert row["kva_rating"] == pytest.approx(30.0)
    # The writer never sets PVSystem.Conn, so this must come from tracing
    # PlainXfmr's delta secondary, not PVSystem's own (always-default) Conn.
    assert row["connection"] == "delta"
    assert row["base_kv"] == pytest.approx(4.16)


def test_storage_row_traces_connection_and_base_kv(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["teststorage"]
    assert row["Type"] == "Storage"
    assert row["kw_rating"] == pytest.approx(35.0)
    assert row["kva_rating"] == pytest.approx(40.0)
    assert row["connection"] == "delta"
    assert row["base_kv"] == pytest.approx(4.16)


def test_source_row(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    row = rows["source"]
    assert row["Type"] == "Source"
    assert row["Phasing"] == "A,B,C"
    assert row["connection"] == "wye"
    assert row["base_kv"] == pytest.approx(13.2)
    # `New Circuit.test ...` creates its default Vsource under the fixed
    # name "source" (not "test") — this circuit's only source, so every
    # asset in the circuit, including the source itself, traces to it.
    assert row["circuit_id"] == "source"


def test_every_row_traces_to_the_circuits_single_source(tmp_path: Path):
    pf = _build_circuit(tmp_path)
    rows = _rows_by_name(pf, tmp_path)

    for asset, row in rows.items():
        assert row["circuit_id"] == "source", f"{asset} has circuit_id={row['circuit_id']!r}"
