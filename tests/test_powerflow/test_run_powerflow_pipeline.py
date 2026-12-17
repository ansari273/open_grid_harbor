"""Tests for the split validation/power-flow pipeline:

- open_grid_harbor.pipeline.run_powerflow_pipeline (solve once, write
  power_flow_results.xlsx/warnings.xlsx/asset_inventory.xlsx +
  powerflow_validation_report.txt, never raise on a solver crash)
- open_grid_harbor.powerflow.build_powerflow_summary_rows (the per-circuit
  grid summary — one row per Vsource)
- open_grid_harbor.validation.dss_validator.validate_conversion /
  validate_powerflow (each only ever populates its own half of
  ValidationResult)
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from open_grid_harbor.constants import SOLVER_MAX_CONTROL_ITER, SOLVER_MAX_ITERATIONS
from open_grid_harbor.pipeline import run_powerflow_pipeline
from open_grid_harbor.powerflow import build_powerflow_summary_rows, redirect_and_solve, solve_master
from open_grid_harbor.validation.dss_validator import validate_conversion, validate_powerflow

_SOLVER_ITER_SUFFIX = (
    f"; Set MaxIterations={SOLVER_MAX_ITERATIONS}; Set MaxControlIter={SOLVER_MAX_CONTROL_ITER}"
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "test_circuit"


@pytest.fixture
def circuit_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "circuit"
    shutil.copytree(FIXTURE_DIR, dest)
    return dest


# ─── validate_conversion / validate_powerflow stay in their own lane ───────


def test_validate_conversion_never_sets_powerflow_fields(circuit_copy: Path, tmp_path: Path):
    no_source_dir = tmp_path / "no_source"
    no_source_dir.mkdir()

    result = validate_conversion(no_source_dir, circuit_copy)

    assert result.pf_converged is None
    assert result.pf_skipped is True
    assert result.pf_mismatches == []
    assert result.graph_result == {}


def test_validate_powerflow_never_sets_conversion_issues(circuit_copy: Path):
    solved = solve_master(circuit_copy)
    assert solved.engine is not None  # sanity: this fixture solves cleanly

    result = validate_powerflow(circuit_copy, solved.engine)

    assert result.issues == []
    assert result.pf_converged is True
    assert result.pf_skipped is False


def test_validate_powerflow_with_no_engine_is_skipped(tmp_path: Path):
    result = validate_powerflow(tmp_path, None)

    assert result.pf_skipped is True
    assert result.issues == []
    assert result.verdict == "PASS"  # no issues, pf_converged is None (not False)


def test_validate_powerflow_mismatch_count_comes_from_the_shared_rows(circuit_copy: Path):
    """The real regression this guards: dss_validator used to recompute
    load/PV mismatches itself, against its own separately-hardcoded 10%
    threshold — silently disagreeing with power_flow_results.xlsx's own "X
    load mismatch(es)" count (from open_grid_harbor.powerflow's 5%/10%
    thresholds) whenever a real mismatch fell between the two. Confirmed
    directly against a real IEEE123 test case: 6 loads flagged by
    powerflow.py's 5% kW threshold, all under dss_validator's own (removed)
    10%, read as "0" in the validation report while power_flow_results.xlsx
    showed 6. Passing load_mismatch_rows/pv_mismatch_rows in directly means
    the count here can only ever equal exactly what was passed, never
    re-derived independently — this is deliberately non-vacuous (uses rows
    that wouldn't naturally occur from circuit_copy's own solve) so it
    fails loudly if that independent-recompute path ever comes back.
    """
    solved = solve_master(circuit_copy)
    assert solved.engine is not None

    fake_load_mismatch_rows = [
        {"Load": "s1", "Bus": "b1", "kW": 40.0, "P": 42.0, "kvar": 20.0, "Q": 21.0},
        {"Load": "s2", "Bus": "b2", "kW": 40.0, "P": 42.0, "kvar": 20.0, "Q": 21.0},
    ]
    fake_pv_mismatch_rows = [
        {"PVSystem": "pv1", "Bus": "b3", "Pmpp": 50.0, "P": -47.0},
    ]

    result = validate_powerflow(
        circuit_copy,
        solved.engine,
        load_mismatch_rows=fake_load_mismatch_rows,
        pv_mismatch_rows=fake_pv_mismatch_rows,
    )

    load_mm = [m for m in result.pf_mismatches if m.kind == "LOAD"]
    pv_mm = [m for m in result.pf_mismatches if m.kind == "PV"]
    assert {m.name for m in load_mm} == {"s1", "s2"}
    assert [m.name for m in pv_mm] == ["pv1"]


def test_validate_powerflow_no_rows_given_means_no_mismatches(circuit_copy: Path):
    """No fallback recompute against the engine when rows aren't passed —
    a direct/standalone caller that never ran build_powerflow_summary gets
    an empty mismatch list, not a silently-independent one — see
    validate_powerflow's own docstring.
    """
    solved = solve_master(circuit_copy)
    result = validate_powerflow(circuit_copy, solved.engine)
    assert result.pf_mismatches == []


def test_run_powerflow_pipeline_verdict_mismatch_count_matches_the_summary_rows(circuit_copy: Path):
    """End-to-end wiring check: powerflow_validation_report.txt's own
    mismatch counts must always equal len(load_mismatch_rows)/
    len(pv_mismatch_rows) — the exact rows power_flow_results.xlsx/
    warnings.xlsx are built from — for any real solve through the full
    pipeline, not just the isolated unit test above.
    """
    pf_result = run_powerflow_pipeline(circuit_copy)

    load_mm = [m for m in pf_result.validation_result.pf_mismatches if m.kind == "LOAD"]
    pv_mm = [m for m in pf_result.validation_result.pf_mismatches if m.kind == "PV"]
    assert len(load_mm) == len(pf_result.load_mismatch_rows)
    assert len(pv_mm) == len(pf_result.pv_mismatch_rows)


def test_validate_powerflow_with_solve_failure_fails_the_verdict(tmp_path: Path):
    # Distinguishes "Master.dss doesn't exist yet" (skip, PASS-eligible,
    # tested above) from "the solver crashed on an existing model" (must
    # FAIL — a crash is not distinguishable from "power flow wasn't run" to
    # the ValidationResult.verdict property, which only ever looks at
    # pf_converged, not pf_skipped).
    result = validate_powerflow(tmp_path, None, solve_failed=True)

    assert result.pf_skipped is False
    assert result.pf_converged is False
    assert result.issues == []
    assert result.verdict == "FAIL"


# ─── build_powerflow_summary_rows ───────────────────────────────────────────


def test_powerflow_summary_rows_shape_on_a_solved_circuit(circuit_copy: Path):
    solved = solve_master(circuit_copy)
    from open_grid_harbor.powerflow import build_powerflow_summary

    pf_summary = build_powerflow_summary(solved.engine, solved.converged, circuit_copy)
    graph_result = {"loops": [], "isolated": [], "isolated_tie_fed": []}

    # This fixture never calls CalcVoltageBases (see BusVoltageBases.dss), so
    # every bus's kVBase is 0 and vmin_pu/vmax_pu legitimately come back None
    # (same reason tests/test_powerflow/test_run_powerflow_summary.py checks
    # per-row rather than assuming a bus has a value) — min/max-selection
    # itself is exercised separately below with synthetic voltage rows.
    rows = build_powerflow_summary_rows(
        solved.engine, solved.converged, pf_summary.voltage_rows, graph_result
    )

    # This fixture (tests/test_circuit/Vsource.dss) has a single circuit —
    # "Edit Vsource.source ..." on the default Vsource a bare `New Circuit`
    # creates, so it keeps that default Name.
    assert len(rows) == 1
    row = rows[0]
    assert row["circuit_id"] == "source"
    assert row["power_flow_converged"] is True
    assert isinstance(row["total_active_loss_kw"], float)
    assert isinstance(row["total_reactive_loss_kvar"], float)
    for n in (1, 2, 3):
        assert isinstance(row[f"grid_total_active_power_p{n}"], float)
        assert isinstance(row[f"grid_total_reactive_power_q{n}"], float)
    # Two parallel Line.dss entries between the same bus pair merge into one
    # graph edge (see graph_validator.build_grid_graph_from_dss), so this
    # fixture is a simple 2-bus radial circuit — no loops, no switches.
    assert row["bus_count"] == 2
    assert row["line_count"] == 2
    assert row["switch_count"] == 0
    assert row["loop_count"] == 0
    assert row["isolated_node_count"] == 0


def test_powerflow_summary_rows_picks_min_max_pu_and_owning_bus():
    voltage_rows = [
        {"Bus": "bus_1", "vmin_pu": 0.94, "vmax_pu": 1.01},
        {"Bus": "bus_2", "vmin_pu": 0.97, "vmax_pu": 1.05},
        {"Bus": "bus_3", "vmin_pu": None, "vmax_pu": None},
    ]

    rows = build_powerflow_summary_rows(None, True, voltage_rows, {})

    assert len(rows) == 1
    row = rows[0]
    assert row["circuit_id"] is None
    assert row["grid_vpu_min"] == 0.94
    assert row["grid_vpu_min_node"] == "bus_1"
    assert row["grid_vpu_max"] == 1.05
    assert row["grid_vpu_max_node"] == "bus_2"


def test_powerflow_summary_rows_with_no_engine_has_null_numeric_fields():
    rows = build_powerflow_summary_rows(None, False, [], {})

    assert len(rows) == 1
    row = rows[0]
    assert row["power_flow_converged"] is False
    assert row["total_active_loss_kw"] is None
    assert row["grid_total_active_power_p1"] is None
    assert row["line_count"] is None
    assert row["loop_count"] == 0
    assert row["isolated_node_count"] == 0


def test_powerflow_summary_rows_with_no_enabled_source_has_null_numeric_fields(tmp_path: Path):
    """A real (non-None) engine that nonetheless has no enabled Vsource at
    all — every source disabled — has no real circuit to report on, so this
    must fall back to the same all-None single row as the no-engine case
    above, not a circuit_id=None row that mixes a zero bus_count (nothing is
    in circuit_by_bus) with whole-grid line/asset counts (every element's
    own circuit resolves to that same None, so a naive per-circuit-id
    filter would otherwise just match all of them) — see
    build_powerflow_summary_rows's docstring.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import build_powerflow_summary

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New Line.L1 Bus1=sourcebus.1.2.3 Bus2=bus2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    pf_summary = build_powerflow_summary(pf, True, tmp_path)
    rows = build_powerflow_summary_rows(pf, True, pf_summary.voltage_rows, {})

    assert len(rows) == 1
    row = rows[0]
    assert row["circuit_id"] is None
    assert row["bus_count"] is None
    assert row["line_count"] is None
    assert row["total_active_loss_kw"] is None


def test_powerflow_summary_rows_split_per_circuit_on_a_two_source_circuit(tmp_path: Path):
    """Regression test for the real pattern this feature was built for: a
    `New Circuit` bare statement's disabled default Vsource.source left in
    place alongside two real, separately-named, enabled sources — each
    feeding its own radial section (see
    test_power_rows_coverage.test_power_rows_skip_a_disabled_vsource_without_crashing
    for the single-real-source variant of this same pattern). Each real
    source must get its own summary row, scoped to just its own bus/line.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import build_powerflow_summary

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    pf("New VSource.sourceB Bus1=busB1.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.LA Bus1=busA1.1.2.3 Bus2=busA2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf("New Line.LB Bus1=busB1.1.2.3 Bus2=busB2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    pf_summary = build_powerflow_summary(pf, True, tmp_path)
    graph_result = {"loops": [], "isolated": [], "isolated_tie_fed": []}
    rows = build_powerflow_summary_rows(pf, True, pf_summary.voltage_rows, graph_result)

    # altdss lowercases every element's .Name on read regardless of the case
    # it was declared with (OpenDSS names are case-insensitive), so
    # circuit_id comes back "sourcea"/"sourceb", not "sourceA"/"sourceB".
    assert {row["circuit_id"] for row in rows} == {"sourcea", "sourceb"}
    for row in rows:
        assert row["bus_count"] == 2
        assert row["line_count"] == 1


def test_trace_circuit_ids_stops_at_an_open_tie_switch():
    """An open Switch=True Line tying two circuits together is normally the
    deliberate electrical boundary between them — walking through it would
    let one circuit's trace "leak" into the other's territory. Regression
    test for that specific case, distinct from _trace_connections (which
    doesn't care about switch state at all, since a wye/delta connection
    isn't affected by whether a switch happens to be open).
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_circuit_ids

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    pf("New VSource.sourceB Bus1=busB1.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.LA Bus1=busA1.1.2.3 Bus2=busA2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf("New Line.LB Bus1=busB1.1.2.3 Bus2=busB2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf(
        "New Line.Tie Phases=3 Switch=True Bus1=busA2.1.2.3 Bus2=busB2.1.2.3 "
        "Length=0.001 Units=ft NormAmps=300"
    )
    pf("Open Line.Tie")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    circuit_by_bus = _trace_circuit_ids(pf)

    # altdss lowercases every element's .Name on read (OpenDSS names are
    # case-insensitive), so circuit_id comes back "sourcea"/"sourceb".
    assert circuit_by_bus["busa1"] == "sourcea"
    assert circuit_by_bus["busa2"] == "sourcea"
    assert circuit_by_bus["busb1"] == "sourceb"
    assert circuit_by_bus["busb2"] == "sourceb"


def test_trace_circuit_ids_assigns_a_lateral_behind_a_normally_open_switch():
    """A dead-end lateral fed by only *one* circuit through a normally-open
    switch (simply switched out right now, not a genuine tie to a second
    circuit) must still carry that circuit's id — not come back unassigned
    just because its only path crosses an open switch. Distinct from the
    tie-switch regression above: busC1 here has no *other* connection at
    all, so there's no second circuit's territory it could ambiguously
    "leak" into.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_circuit_ids

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.LA Bus1=busA1.1.2.3 Bus2=busA2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf(
        "New Line.Lateral Phases=3 Switch=True Bus1=busA2.1.2.3 Bus2=busC1.1.2.3 "
        "Length=1 Units=ft NormAmps=300"
    )
    pf("Open Line.Lateral")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    circuit_by_bus = _trace_circuit_ids(pf)

    assert circuit_by_bus["busa1"] == "sourcea"
    assert circuit_by_bus["busa2"] == "sourcea"
    assert circuit_by_bus["busc1"] == "sourcea"


def test_trace_circuit_ids_leaves_a_fully_isolated_bus_unassigned():
    """A bus with no path to any enabled source at all — not even through
    an open switch — is a genuinely isolated island, not just a lateral
    switched out from a real circuit. It must stay unassigned (None
    downstream) so callers can tell it apart from the "behind an
    open switch" case above instead of
    attributing it to a circuit it has no real path to.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_circuit_ids

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.LA Bus1=busA1.1.2.3 Bus2=busA2.1.2.3 Length=1 Units=ft NormAmps=300")
    # busD1/busD2 have no connection whatsoever to busA1/busA2.
    pf("New Line.LD Bus1=busD1.1.2.3 Bus2=busD2.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    circuit_by_bus = _trace_circuit_ids(pf)

    assert circuit_by_bus["busa1"] == "sourcea"
    assert circuit_by_bus["busa2"] == "sourcea"
    assert "busd1" not in circuit_by_bus
    assert "busd2" not in circuit_by_bus


def test_trace_circuit_ids_traces_through_a_series_reactor_bridge():
    """A regulator modeled autotransformer-style commonly wires its two
    sides together with one series Reactor per phase (a jumper/bypass
    connecting a "cable" bus to the regulated bus) rather than a second
    Transformer winding — the Transformer's own winding for that side is
    instead a same-bus auxiliary node (e.g. ".4"), which
    graph_validator._add_raw_edge already drops rather than treating as a
    real branch. Before this fix, _trace_circuit_ids only ever looked at
    Line/Transformer, so that reactor bridge was invisible to it: busReg
    and everything past it kept a fully solved, non-zero voltage result but
    came back with no circuit_id at all, which made them look isolated
    right alongside genuinely unreachable buses — even though the system
    isn't actually isolated there at all.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_circuit_ids

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    pf("New Line.LA Bus1=busA1.1.2.3 Bus2=busCable.1.2.3 Length=1 Units=ft NormAmps=300")
    # The autotransformer-style regulator's own Transformer winding never
    # bridges busCable to busReg — both its own terminals resolve to busReg
    # (the ".4" auxiliary node collapses to the same bus name) — so the
    # *only* real connection between busCable and busReg is these three
    # per-phase series reactors.
    pf("New Reactor.RegA phases=1 Bus1=busCable.1 Bus2=busReg.1 R=0.01 X=0.01")
    pf("New Reactor.RegB phases=1 Bus1=busCable.2 Bus2=busReg.2 R=0.01 X=0.01")
    pf("New Reactor.RegC phases=1 Bus1=busCable.3 Bus2=busReg.3 R=0.01 X=0.01")
    pf("New Line.LDown Bus1=busReg.1.2.3 Bus2=busDown.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    circuit_by_bus = _trace_circuit_ids(pf)

    assert circuit_by_bus["busa1"] == "sourcea"
    assert circuit_by_bus["buscable"] == "sourcea"
    assert circuit_by_bus["busreg"] == "sourcea"
    assert circuit_by_bus["busdown"] == "sourcea"


def test_trace_connections_traces_through_a_series_reactor_bridge():
    """Same autotransformer-style regulator shape as
    test_trace_circuit_ids_traces_through_a_series_reactor_bridge above (a
    series Reactor per phase bridging busCable to busReg, not a second
    Transformer winding) — _trace_connections had the exact same
    Line/Transformer-only-adjacency gap _trace_circuit_ids was already fixed
    for: before this fix, busReg and everything past it (busDown) was never
    reached by the BFS at all, so a caller looking up their connection fell
    back to the "wye" default regardless of the delta secondary upstream of
    the reactor bridge.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_connections, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceA Bus1=busA1.1.2.3 pu=1.0 basekv=13.2")
    # Delta secondary — everything downstream of busXfmr2 (across the
    # reactor bridge too) should trace as "delta".
    pf(
        "New Transformer.XF Phases=3 Windings=2 "
        "Buses=(busA1.1.2.3, busXfmr2.1.2.3) "
        "Conns=(wye, delta) kVs=(13.2, 4.8) kVAs=(1000, 1000)"
    )
    pf("New Line.LA Bus1=busXfmr2.1.2.3 Bus2=busCable.1.2.3 Length=1 Units=ft NormAmps=300")
    pf("New Reactor.RegA phases=1 Bus1=busCable.1 Bus2=busReg.1 R=0.01 X=0.01")
    pf("New Reactor.RegB phases=1 Bus1=busCable.2 Bus2=busReg.2 R=0.01 X=0.01")
    pf("New Reactor.RegC phases=1 Bus1=busCable.3 Bus2=busReg.3 R=0.01 X=0.01")
    pf("New Line.LDown Bus1=busReg.1.2.3 Bus2=busDown.1.2.3 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    connection_by_bus = _trace_connections(pf, regulator_transformer_names(pf))

    assert connection_by_bus["busa1"] == "wye"
    assert connection_by_bus["busxfmr2"] == "delta"
    assert connection_by_bus["buscable"] == "delta"
    assert connection_by_bus["busreg"] == "delta"
    assert connection_by_bus["busdown"] == "delta"


def test_validate_powerflow_flags_a_single_phase_line_on_a_delta_bus(tmp_path: Path):
    """dss_validator._check_delta_single_phase_lines — a single-phase Line
    on a delta-connected bus (traced the same way as the reactor-bridge
    tests above) is a phase-coverage issue exactly like
    check_phase_coverage_dss's own line_extra_phase/load_missing_phase
    ones, and must land in the same ValidationResult.graph_result[
    "phase_issues"] bucket rather than only a free-text log line — that
    bucket is what feeds warnings.xlsx's phase_coverage_issues sheet and
    the API's warnings.phaseCoverageIssues field (see
    powerflow.build_topology_issue_rows / pipeline.py).
    """
    from altdss import altdss

    # Bus/element names distinct from the reactor-bridge tests above —
    # verified directly that reusing the same names (even across separate
    # altdss.NewContext() calls) leaks stale state between tests and makes
    # this test order-dependent, so every name here is unique to it.
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.deltaphasetest basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.sourceDPT Bus1=busDPT1.1.2.3 pu=1.0 basekv=13.2")
    pf(
        "New Transformer.XFDPT Phases=3 Windings=2 "
        "Buses=(busDPT1.1.2.3, busDPT2.1.2.3) "
        "Conns=(wye, delta) kVs=(13.2, 4.8) kVAs=(1000, 1000)"
    )
    # Genuinely single-conductor (phase A only) tap off the delta secondary.
    pf("New Line.LDPTDelta Bus1=busDPT2.1 Bus2=busDPTDown.1 Phases=1 Length=1 Units=ft NormAmps=300")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    result = validate_powerflow(tmp_path, pf)

    delta_issues = [
        i for i in result.graph_result["phase_issues"] if i["issue_type"] == "delta_single_phase"
    ]
    assert len(delta_issues) == 1
    issue = delta_issues[0]
    assert issue["asset"].lower() == "ldptdelta"
    assert issue["asset_type"] == "Line"
    assert issue["bus"] == "busdpt2"
    assert issue["phases_problem"] == ["A"]


def test_build_voltage_row_uses_line_to_line_pu_on_a_delta_bus():
    """powerflow._build_voltage_row — a delta-connected bus's vmin_pu/
    vmax_pu must come from its line-to-line reading(s), never a
    line-to-neutral one, regardless of how imbalanced the bus's own
    per-phase magnitudes are (the exact failure mode from the real report:
    a 2-conductor delta bus's *other* phase, with no line-to-line pair of
    its own to fall back to, used to silently fall back to a
    line-to-neutral reading checked against a nonsensical base).

    Unequal loads on the two legs of a 2-conductor delta bus force a real
    voltage imbalance between phases 1 and 2, so this also proves the
    branch selection isn't a coincidence of a perfectly balanced circuit
    (where the line-to-line and line-to-neutral formulas happen to agree
    algebraically regardless of which one is used).
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _build_voltage_row, _ll_base_factor

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.vrowtest basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcVR Bus1=busVRSrc.1.2 pu=1.0 basekv=4.8 Phases=2")
    pf(
        "New Line.LVR Bus1=busVRSrc.1.2 Bus2=busVR.1.2 Phases=2 Length=2000 "
        "Units=ft R1=1.5 X1=0.5 NormAmps=100"
    )
    # Deliberately unequal per-phase loading — forces busVR's two phases to
    # solve at genuinely different magnitudes.
    pf("New Load.LdVR1 Bus1=busVR.1 Phases=1 kV=2.77 kW=200 kvar=80 Model=1")
    pf("New Load.LdVR2 Bus1=busVR.2 Phases=1 kV=2.77 kW=20 kvar=8 Model=1")
    pf.Solution.Solve()
    assert pf.Solution.Converged
    pf("SetkVBase busVR kVLL=4.8")

    bus = next(a for a in pf.Bus if a.Name.lower() == "busvr")
    assert list(bus.Nodes) == [1, 2]  # only phases 1/2 present — no LL pair but (1,2)

    # base_kv is the caller's job now (see _trace_base_kv) — this test is
    # purely about _build_voltage_row's own delta-vs-wye pu selection, so
    # bus.kVBase (still correct for this plain SetkVBase-based synthetic
    # circuit) is passed straight through rather than tracing it.
    delta_row = _build_voltage_row(bus, True, {}, "delta", bus.kVBase)
    assert delta_row["vph1_abs"] != pytest.approx(delta_row["vph2_abs"])  # genuinely imbalanced
    assert delta_row["vll12_abs"] is not None
    assert delta_row["vll23_abs"] is None
    assert delta_row["vll31_abs"] is None
    ln_base = delta_row["base_kv"] * 1000.0
    factor = _ll_base_factor(delta_row["vph1_angle"], delta_row["vph2_angle"])
    expected_ll_pu = delta_row["vll12_abs"] / (ln_base * factor)
    # Only one LL pair exists at this bus, so both min and max collapse to
    # that same single reading — never a per-phase line-to-neutral one.
    assert delta_row["vmin_pu"] == pytest.approx(expected_ll_pu)
    assert delta_row["vmax_pu"] == pytest.approx(expected_ll_pu)

    wye_row = _build_voltage_row(bus, True, {}, "wye", bus.kVBase)
    expected_vph1_pu = delta_row["vph1_abs"] / ln_base
    expected_vph2_pu = delta_row["vph2_abs"] / ln_base
    assert wye_row["vmin_pu"] == pytest.approx(min(expected_vph1_pu, expected_vph2_pu))
    assert wye_row["vmax_pu"] == pytest.approx(max(expected_vph1_pu, expected_vph2_pu))
    # The two connection types must disagree here, given the imbalance —
    # confirms delta doesn't silently fall through to the wye computation.
    assert delta_row["vmin_pu"] != pytest.approx(wye_row["vmin_pu"])


def test_trace_base_kv_uses_declared_winding_kv_not_bus_kvbase():
    """powerflow._trace_base_kv — reproduces the real-world failure
    directly: a single-phase (Transformer.Phases=1), 3-winding,
    delta/wye/wye split-phase service transformer rated 12.47/0.12/0.12 kV
    (a common US center-tapped distribution transformer shape). OpenDSS's
    own Bus.kVBase can't be trusted for this shape on a foreign,
    CalcVoltageBases-based model (verified directly against a real
    feeder: an already-correct 0.12 kV Bus.kVBase got silently turned into
    0.104 kV by a since-removed correction that assumed Bus.kVBase is
    *always* declared-line-to-line/sqrt(3) — an 8% understatement large
    enough to flag a healthy bus as a false overvoltage).

    _trace_base_kv sidesteps Bus.kVBase entirely: the secondary's own
    declared kv=0.12 is used directly (a single-phase transformer's wye
    winding kV is already the line-to-neutral-equivalent value, per
    OpenDSS's own documented Transformer convention — see
    _winding_ln_kv), and the delta primary's declared kv=12.47 (the
    backbone's own line-to-line class) is divided by sqrt(3) to seed the
    primary bus's own reference.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_base_kv, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.basekvtest basekv=12.47 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcBKV Bus1=busBKV1.1.2.3 pu=1.0 basekv=12.47")
    pf(
        "New Transformer.XFBKV phases=1 windings=3 "
        "wdg=1 conn=delta bus=busBKV1.1.3 kv=12.47 kva=25 "
        "wdg=2 conn=wye bus=busBKV2.1.0 kv=0.12 kva=25 "
        "wdg=3 conn=wye bus=busBKV2.0.2 kv=0.12 kva=25"
    )
    pf.Solution.Solve()
    assert pf.Solution.Converged

    base_kv_by_bus = _trace_base_kv(pf, regulator_transformer_names(pf))

    assert base_kv_by_bus["busbkv2"] == pytest.approx(0.12)
    # Primary bus keeps the 12.47 kV backbone's own line-to-neutral-
    # equivalent reference (a genuine multi-phase system, so /sqrt(3)
    # applies as usual).
    assert base_kv_by_bus["busbkv1"] == pytest.approx(12.47 / 3**0.5)


def test_trace_base_kv_treats_a_multiphase_regulator_transformer_as_normal():
    """_trace_base_kv — a regulator (RegControl-tagged) transformer that
    carries every available phase in and out on both windings (Phases>=2)
    is a genuine multi-phase transformer with its own trustworthy declared
    kV, not the single-phase autotransformer-style regulator shape whose
    declared kV is unreliable (see this function's own docstring).
    Reproduces the real-world failure directly: a real substation
    transformer (230kV delta primary / 34.5kV wye secondary, Phases=3,
    with a RegControl on winding 2 for LTC tap control) — before this
    fix, ANY RegControl-tagged transformer was excluded from changing the
    base, so the true 34.5kV secondary base was skipped in favor of the
    230kV primary's own base, reporting a healthy bus as ~0.16 pu instead
    of the correct ~1.04 pu.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_base_kv, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.subxfmrtest basekv=230 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcSUB Bus1=busSUBPrim.1.2.3 pu=1.0 basekv=230")
    pf(
        "New Transformer.SubXFMRTest Phases=3 Windings=2 "
        "wdg=1 conn=delta bus=busSUBPrim kv=230 kva=45000 "
        "wdg=2 conn=wye bus=busSUBSec kv=34.5 kva=45000 mintap=0.9 maxtap=1.1"
    )
    pf(
        "New RegControl.SubXFMRTest_Reg transformer=SubXFMRTest winding=2 "
        "vreg=123.0 band=3 ptratio=166"
    )
    pf.Solution.Solve()
    assert pf.Solution.Converged

    reg_xfmr_names = regulator_transformer_names(pf)
    assert "subxfmrtest" in reg_xfmr_names  # confirms it really is regulator-tagged

    base_kv_by_bus = _trace_base_kv(pf, reg_xfmr_names)
    assert base_kv_by_bus["bussubsec"] == pytest.approx(34.5 / 3**0.5)
    assert base_kv_by_bus["bussubprim"] == pytest.approx(230 / 3**0.5)


def test_trace_base_kv_treats_a_180_degree_delta_tagged_secondary_as_split_phase():
    """_trace_base_kv / _winding_ln_kv — a single-phase (Phases=1),
    2-winding transformer whose secondary is tagged "delta" with exactly
    two conductors (no neutral) can *still* be a genuine split-phase
    secondary (the two ends of one center-tapped winding, 180 degrees
    apart) rather than a real phase-to-phase tap off a 3-phase system (120
    degrees) — the "delta" tag alone doesn't distinguish the two, only the
    winding's own solved angles do (see _winding_ln_kv's own docstring).

    Reproduces a real reported failure directly, via a synthetic circuit
    with the same shape (Phases=1, Windings=2, wdg=1 wye single-node
    primary, wdg=2 delta 2-node secondary) confirmed by direct simulation
    to solve 180 degrees apart: the old conn=="delta"-always-sqrt(3) rule
    landed on 4.8/sqrt(3) = 2.77kV instead of the correct 4.8/2 = 2.4kV,
    understating this bus's own per-unit voltage readings by ~16%.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_base_kv, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.splitdeltatest basekv=12.47 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcSPLIT Bus1=busSPLITPrim.2 pu=1.0 basekv=7.2 Phases=1")
    pf(
        "New Transformer.SplitDeltaTest Phases=1 Windings=2 "
        "wdg=1 conn=wye bus=busSPLITPrim.2 kv=7.2 kva=25 "
        "wdg=2 conn=delta bus=busSPLITSec.2.3 kv=4.8 kva=25"
    )
    pf("New Load.SplitDeltaLoad Bus1=busSPLITSec.2.3 kV=4.8 kW=10 kvar=5 Phases=1 Model=1")
    pf.Solution.Solve()
    assert pf.Solution.Converged

    base_kv_by_bus = _trace_base_kv(pf, regulator_transformer_names(pf))

    assert base_kv_by_bus["bussplitsec"] == pytest.approx(4.8 / 2.0)
    assert base_kv_by_bus["bussplitsec"] != pytest.approx(4.8 / 3**0.5)


def test_trace_base_kv_keeps_sqrt3_for_a_genuine_120_degree_wye_tap():
    """Companion to the test above — a normal two-of-three-phase wye tap
    (120 degrees apart, a real multi-phase system, not a split-phase
    secondary) must still divide by sqrt(3) as before; the new angle check
    must only ever change behavior for a genuinely 180-degree pair.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_base_kv, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.normaltaptest basekv=12.47 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcTAP Bus1=busTAPPrim.1.2.3 pu=1.0 basekv=12.47")
    pf(
        "New Transformer.NormalTapTest Phases=3 Windings=2 "
        "wdg=1 conn=wye bus=busTAPPrim.1.2.3 kv=12.47 kva=500 "
        "wdg=2 conn=wye bus=busTAPSec.1.2.3 kv=4.8 kva=500"
    )
    pf.Solution.Solve()
    assert pf.Solution.Converged

    base_kv_by_bus = _trace_base_kv(pf, regulator_transformer_names(pf))

    assert base_kv_by_bus["bustapsec"] == pytest.approx(4.8 / 3**0.5)


def test_trace_base_kv_still_skips_a_single_phase_regulator_transformer():
    """Companion to the test above — a genuinely single-phase (Phases=1)
    regulator transformer (the autotransformer-style shape this driver's
    own CYME writer uses for a fine-tuning LTC bank) must still be
    skipped: its own declared secondary kV is a small series-boost
    winding rating, not the real bus voltage, so the upstream base must
    still pass through unchanged for it.
    """
    from altdss import altdss

    from open_grid_harbor.powerflow import _trace_base_kv, regulator_transformer_names

    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.regskiptest basekv=13.2 pu=1.0 phases=3 bus1=sourcebus")
    pf("Edit VSource.source enabled=N")
    pf("New VSource.srcREGSKIP Bus1=busREGSKIP1.1 pu=1.0 basekv=4.8 Phases=1")
    pf(
        "New Transformer.RegSkipTest Phases=1 Windings=2 "
        "wdg=1 conn=delta bus=busREGSKIP1.1 kv=4.8 kva=100 "
        "wdg=2 conn=delta bus=busREGSKIP2.1 kv=0.48 kva=100"
    )
    pf(
        "New RegControl.RegSkipTest_Reg transformer=RegSkipTest winding=2 "
        "vreg=120.0 band=2 ptratio=40"
    )
    pf.Solution.Solve()
    assert pf.Solution.Converged

    reg_xfmr_names = regulator_transformer_names(pf)
    assert "regskiptest" in reg_xfmr_names

    base_kv_by_bus = _trace_base_kv(pf, reg_xfmr_names)
    # Passes through unchanged — NOT derived from the regulator's own
    # (unreliable, small-series-winding) declared secondary kv=0.48.
    assert base_kv_by_bus["busregskip2"] == pytest.approx(base_kv_by_bus["busregskip1"])
    assert base_kv_by_bus["busregskip2"] != pytest.approx(0.48)


# ─── run_powerflow_pipeline: solve once, write outputs, never raise ────────


def test_run_powerflow_pipeline_writes_all_outputs(circuit_copy: Path):
    result = run_powerflow_pipeline(circuit_copy)

    assert result.converged is True
    assert result.solve_error is None
    assert result.inventory_rows
    assert (circuit_copy / "power_flow_results.xlsx").exists()
    assert (circuit_copy / "warnings.xlsx").exists()
    assert (circuit_copy / "asset_inventory.xlsx").exists()
    assert (circuit_copy / "powerflow_validation_report.txt").exists()
    # No conversion_result passed in -> standalone flow -> validation_report.txt
    # (the conversion-only report) is not touched by this call.
    assert not (circuit_copy / "validation_report.txt").exists()


def test_run_powerflow_pipeline_merges_conversion_result_when_chained(circuit_copy: Path, tmp_path: Path):
    no_source_dir = tmp_path / "no_source"
    no_source_dir.mkdir()
    conversion_result = validate_conversion(no_source_dir, circuit_copy)

    result = run_powerflow_pipeline(circuit_copy, conversion_result=conversion_result)

    assert result.converged is True
    combined_report = (circuit_copy / "validation_report.txt").read_text(encoding="utf-8")
    assert "VERDICT: PASS" in combined_report
    # Merged report carries both halves: conversion SUMMARY stats and the
    # power-flow/topology section validate_conversion() alone never produces.
    assert "TOPOLOGY" in combined_report
    assert "All topology checks passed" in combined_report


class _BoomAltDSS:
    """Stand-in for the altdss module-level singleton whose NewContext()
    always raises — used to simulate a solver crash. The real `altdss`
    object rejects attribute assignment (NewContext is read-only on it), so
    the tests below replace the whole `powerflow.altdss` module-level name
    instead of patching an attribute on the real singleton.
    """

    def NewContext(self):
        raise RuntimeError("altdss blew up")


def test_run_powerflow_pipeline_never_raises_on_solver_crash(circuit_copy: Path, monkeypatch):
    import open_grid_harbor.powerflow as powerflow_module

    monkeypatch.setattr(powerflow_module, "altdss", _BoomAltDSS())

    result = run_powerflow_pipeline(circuit_copy)

    assert result.converged is False
    assert result.solve_error == "altdss blew up"
    assert (
        result.solve_command
        == f'Redirect "{circuit_copy / "Master.dss"}"; Set LoadMult=1.0{_SOLVER_ITER_SUFFIX}'
    )
    # A solver crash must fail the verdict, same as a solved-but-non-convergent
    # model — distinct from pf_skipped=True (Master.dss simply not found),
    # which stays PASS-eligible (see test_validate_powerflow_with_no_engine_is_skipped
    # vs test_validate_powerflow_with_solve_failure_fails_the_verdict).
    assert result.validation_result.pf_skipped is False
    assert result.validation_result.pf_converged is False
    assert result.verdict == "FAIL"
    report = (circuit_copy / "powerflow_validation_report.txt").read_text(encoding="utf-8")
    assert "VERDICT: FAIL" in report
    assert "NO — FAIL" in report


def test_solve_master_captures_command_and_error_on_solver_crash(circuit_copy: Path, monkeypatch):
    import open_grid_harbor.powerflow as powerflow_module

    monkeypatch.setattr(powerflow_module, "altdss", _BoomAltDSS())

    result = powerflow_module.solve_master(circuit_copy)

    assert result.engine is None
    assert result.converged is False
    assert (
        result.command
        == f'Redirect "{circuit_copy / "Master.dss"}"; Set LoadMult=1.0{_SOLVER_ITER_SUFFIX}'
    )
    assert result.error == "altdss blew up"


# ─── load_mult (uniform load scaling) ───────────────────────────────


def test_redirect_and_solve_defaults_load_mult_to_one(circuit_copy: Path):
    pf_engine = redirect_and_solve(circuit_copy / "Master.dss")

    assert pf_engine.Solution.LoadMult == 1.0


def test_redirect_and_solve_applies_a_custom_load_mult(circuit_copy: Path):
    pf_engine = redirect_and_solve(circuit_copy / "Master.dss", load_mult=1.5)

    assert pf_engine.Solution.LoadMult == 1.5


def test_solve_master_passes_load_mult_through_to_the_engine(circuit_copy: Path):
    result = solve_master(circuit_copy, load_mult=0.5)

    assert (
        result.command
        == f'Redirect "{circuit_copy / "Master.dss"}"; Set LoadMult=0.5{_SOLVER_ITER_SUFFIX}'
    )
    assert result.engine.Solution.LoadMult == 0.5


def test_run_powerflow_pipeline_passes_load_mult_through_to_the_engine(circuit_copy: Path):
    result = run_powerflow_pipeline(circuit_copy, load_mult=2.0)

    assert (
        result.solve_command
        == f'Redirect "{circuit_copy / "Master.dss"}"; Set LoadMult=2.0{_SOLVER_ITER_SUFFIX}'
    )
