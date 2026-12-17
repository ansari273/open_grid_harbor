"""Shared CYME -> OpenDSS conversion + validation + power-flow pipeline.

batch.py runs many circuits through these functions; import them
directly to use the pipeline from your own Python code.

Conversion and power flow are deliberately separate entry points
(convert_one/validate_conversion_one vs. run_powerflow_pipeline), so a
snapshot power flow can also run standalone against a previously converted
model. See validation/dss_validator.py for the matching
validate_conversion/validate_powerflow split.
"""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NamedTuple, Optional

from loguru import logger

from open_grid_harbor.excel_export import write_powerflow_excel_workbooks
from open_grid_harbor.log_sections import SectionedLog
from open_grid_harbor.readers.cyme.reader import Reader as CymeReader
from open_grid_harbor.writers.opendss.write import Writer
from open_grid_harbor.powerflow import (
    build_powerflow_summary,
    build_powerflow_summary_rows,
    build_topology_issue_rows,
    solve_master,
)
from open_grid_harbor.validation.dss_validator import (
    Issue,
    ValidationResult,
    merge_results,
    render_combined_report,
    render_conversion_report,
    render_powerflow_report,
    resolve_source_file,
    validate_conversion,
    validate_powerflow,
)

_VALIDATION_STATE_FILENAME = "validation_state.json"


def convert_one(source_path: Path, output_path: Path) -> None:
    """
    Read CYME → write OpenDSS.

    Grid topology validation (radiality, isolation, phase coverage) happens
    later, as part of run_powerflow_pipeline(), directly on the
    compiled/solved AltDSS model — not here, since the pre-write CYME/GDM
    system graph can diverge from the real electrical topology.
    """
    logger.info(f"Reading CYME: {source_path.name}")
    t0 = time.perf_counter()

    reader = CymeReader(
        resolve_source_file(source_path, "Network.txt"),
        resolve_source_file(source_path, "Equipment.txt"),
        # Real-world CYME exports have been seen naming this file
        # "Loads.txt" (plural) rather than "Load.txt" — see
        # resolve_source_file's own docstring.
        resolve_source_file(source_path, ["Load.txt", "Loads.txt"]),
    )
    system = reader.get_system()
    logger.info(f"  Read complete ({time.perf_counter() - t0:.1f}s)")

    logger.info("  Writing OpenDSS …")
    t1 = time.perf_counter()
    writer = Writer(system)
    writer.write(output_path, separate_substations=False, separate_feeders=False)
    logger.info(f"  Write complete ({time.perf_counter() - t1:.1f}s)")


def _write_validation_state(result: ValidationResult, output_path: Path) -> None:
    """Serialize a validate_conversion() result's issues/stats/circuit next to
    validation_report.txt, so a later, separate power-flow run can merge it with a
    validate_powerflow() result into one combined report without re-running
    the conversion checks — see load_conversion_validation_state() and
    merge_results().
    """
    data = {
        "circuit": result.circuit,
        "issues": [{"rule": i.rule, "asset": i.asset, "message": i.message} for i in result.issues],
        "stats": result.stats,
    }
    (output_path / _VALIDATION_STATE_FILENAME).write_text(json.dumps(data), encoding="utf-8")


def load_conversion_validation_state(output_path: Path) -> Optional[ValidationResult]:
    """Load a validation_state.json sidecar written by validate_conversion_one(),
    or None if this project has no conversion validation state (e.g. the
    power flow running standalone against a model that was not produced by
    this converter). See merge_results().
    """
    state_path = output_path / _VALIDATION_STATE_FILENAME
    if not state_path.exists():
        return None
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return ValidationResult(
        circuit=data.get("circuit", ""),
        issues=[Issue(**issue) for issue in data.get("issues", [])],
        stats=data.get("stats", {}),
        pf_skipped=True,
    )


def validate_conversion_one(
    source_path: Path,
    output_path: Path,
    warnings: Optional[list[str]] = None,
    sectioned_log: Optional[SectionedLog] = None,
) -> ValidationResult:
    """
    Run the conversion-fidelity checks (validate_conversion) and save a
    conversion-only report (validation_report.txt) plus a validation_state.json
    sidecar for a later chained power-flow run to merge with (see
    load_conversion_validation_state/merge_results).

    ``warnings`` - every logger.warning() message captured for this circuit
    during conversion and validation - is appended as a WARNINGS section at
    the tail of the saved report. Ignored in favor of a live
    ``sectioned_log.warnings`` snapshot when ``sectioned_log`` is given.

    Returns the ValidationResult (``.verdict == "PASS"`` for pass/fail — note
    this verdict only reflects conversion-fidelity issues, not power-flow
    convergence, see run_powerflow_pipeline() for that), so the caller can
    feed it straight into run_powerflow_pipeline(conversion_result=...) for
    the chained flow without re-running these checks.
    """
    logger.info("  Validating DSS output (conversion checks) …")

    result = validate_conversion(source_path, output_path)
    report_warnings = sectioned_log.warnings if sectioned_log else warnings
    report = render_conversion_report(result, source_path, output_path, warnings=report_warnings)

    report_path = output_path / "validation_report.txt"
    report_path.write_text(report, encoding="utf-8")
    _write_validation_state(result, output_path)
    logger.info(f"  Validation report saved → {report_path.name}")
    logger.info(f"  Conversion verdict: {result.verdict}")

    return result


class PowerflowPipelineResult(NamedTuple):
    converged: bool
    voltage_rows: list[dict[str, Any]]
    power_rows: list[dict[str, Any]]
    inventory_rows: list[dict[str, Any]]
    summary_rows: list[dict[str, Any]]
    # The same six row sets written to warnings.xlsx's sheets (see
    # excel_export.write_powerflow_excel_workbooks) — exposed here too so
    # callers can use them directly without reading the workbook back.
    load_mismatch_rows: list[dict[str, Any]]
    pv_mismatch_rows: list[dict[str, Any]]
    zero_kw_load_rows: list[dict[str, Any]]
    loop_rows: list[dict[str, Any]]
    isolated_rows: list[dict[str, Any]]
    phase_rows: list[dict[str, Any]]
    validation_result: ValidationResult
    report_text: str
    solve_command: Optional[str]
    solve_error: Optional[str]
    # Populated only when conversion_result was given (the chained flow):
    # the merged ValidationResult/report text written to validation_report.txt,
    # and the overall verdict resolved from it. When conversion_result is
    # None (standalone flow), verdict falls back to validation_result.verdict
    # (opendss-model checks only) and the combined_* fields stay None — the
    # caller doesn't need to re-derive this itself.
    combined_result: Optional[ValidationResult]
    combined_report_text: Optional[str]
    verdict: str


def run_powerflow_pipeline(
    output_path: Path,
    conversion_result: Optional[ValidationResult] = None,
    warnings: Optional[list[str]] = None,
    sectioned_log: Optional[SectionedLog] = None,
    source_path: Optional[Path] = None,
    load_mult: float = 1.0,
) -> PowerflowPipelineResult:
    """
    Solve output_path/Master.dss exactly once and run everything that depends
    on that solved engine: the voltage/power-flow CSV summaries
    (powerflow.build_powerflow_summary), the per-circuit grid summary
    (powerflow_summary.csv — one row per Vsource, see
    powerflow.build_powerflow_summary_rows), and the opendss-model
    validation (power-flow convergence/mismatch + topology —
    validate_powerflow).

    ``load_mult`` is passed straight through to powerflow.solve_master — a
    uniform load-scaling factor (OpenDSS's own ``Set LoadMult=``). Defaults to 1.0 (no scaling).

    Always writes powerflow_validation_report.txt (opendss-model checks
    only). If ``conversion_result`` is given (the chained convert->powerflow
    flow — see load_conversion_validation_state()), also merges it in and
    overwrites validation_report.txt with the full combined report, matching
    the original single-pass report shape. ``source_path``, if given, is
    shown in that combined report's header (pass None
    when the original CYME source directory isn't available).

    Never raises on a solver failure — see powerflow.solve_master(); a solver
    crash is captured as PowerflowPipelineResult.solve_error, not an
    exception.

    ``sectioned_log``, if given, splits this call's own logging into its two
    named sub-phases ("SOLVER" for the solve itself, "POWERFLOW VALIDATION"
    for everything downstream of it) within the caller's SectionedLog —
    kept here rather than at each call site so every caller gets
    identical section boundaries without duplicating this orchestration.
    """
    output_path = Path(output_path)

    # Each sub-phase logs its own duration and the bus count.
    with sectioned_log.section("SOLVER") if sectioned_log else nullcontext():
        t0 = time.perf_counter()
        solved = solve_master(output_path, load_mult=load_mult)
        bus_count = len(solved.engine.BusNames()) if solved.engine is not None else 0
        logger.info(f"  Solved Master.dss ({bus_count} bus(es)) in {time.perf_counter() - t0:.2f}s")

        t0 = time.perf_counter()
        pf_summary = build_powerflow_summary(solved.engine, solved.converged, output_path)
        logger.info(f"  Built power-flow summary ({bus_count} bus(es)) in {time.perf_counter() - t0:.2f}s")

    with sectioned_log.section("POWERFLOW VALIDATION") if sectioned_log else nullcontext():
        t0 = time.perf_counter()
        validation_result = validate_powerflow(
            output_path,
            solved.engine,
            solve_failed=solved.error is not None,
            load_mismatch_rows=pf_summary.load_mismatch_rows,
            pv_mismatch_rows=pf_summary.pv_mismatch_rows,
        )
        logger.info(f"  Validated topology ({bus_count} bus(es)) in {time.perf_counter() - t0:.2f}s")
        topology_rows = build_topology_issue_rows(validation_result.graph_result)

        summary_rows = build_powerflow_summary_rows(
            solved.engine, solved.converged, pf_summary.voltage_rows, validation_result.graph_result,
        )

        t0 = time.perf_counter()
        write_powerflow_excel_workbooks(output_path, summary_rows, pf_summary, topology_rows)
        logger.info(f"  Wrote power-flow workbooks ({bus_count} bus(es)) in {time.perf_counter() - t0:.2f}s")
        logger.info(
            "  Power flow workbooks saved → power_flow_results.xlsx, warnings.xlsx, "
            "asset_inventory.xlsx"
        )

        # Prefer a live snapshot from sectioned_log, taken here (after the
        # SOLVER/POWERFLOW VALIDATION sections above have already logged
        # everything they're going to) over the warnings= param, which — if
        # the caller captured it before calling this function — couldn't
        # possibly include warnings from this call's own sections yet.
        report_warnings = sectioned_log.warnings if sectioned_log else warnings
        report_text = render_powerflow_report(validation_result, output_path, warnings=report_warnings)
        (output_path / "powerflow_validation_report.txt").write_text(report_text, encoding="utf-8")
        logger.info("  Power flow validation report saved → powerflow_validation_report.txt")

        combined_result: Optional[ValidationResult] = None
        combined_report_text: Optional[str] = None
        if conversion_result is not None:
            combined_result = merge_results(conversion_result, validation_result)
            combined_report_text = render_combined_report(
                combined_result, source_path, output_path, warnings=report_warnings
            )
            (output_path / "validation_report.txt").write_text(combined_report_text, encoding="utf-8")
            logger.info("  Combined validation report saved → validation_report.txt")
            logger.info(f"  Combined verdict: {combined_result.verdict}")

    return PowerflowPipelineResult(
        converged=solved.converged,
        voltage_rows=pf_summary.voltage_rows,
        power_rows=pf_summary.power_rows,
        inventory_rows=pf_summary.inventory_rows,
        summary_rows=summary_rows,
        load_mismatch_rows=pf_summary.load_mismatch_rows,
        pv_mismatch_rows=pf_summary.pv_mismatch_rows,
        zero_kw_load_rows=pf_summary.zero_kw_load_rows,
        loop_rows=topology_rows.get("loop_rows", []),
        isolated_rows=topology_rows.get("isolated_rows", []),
        phase_rows=topology_rows.get("phase_rows", []),
        validation_result=validation_result,
        report_text=report_text,
        solve_command=solved.command,
        solve_error=solved.error,
        combined_result=combined_result,
        combined_report_text=combined_report_text,
        verdict=combined_result.verdict if combined_result is not None else validation_result.verdict,
    )
