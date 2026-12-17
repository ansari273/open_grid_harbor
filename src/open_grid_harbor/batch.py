"""Convert and solve many circuits in one run.

Shared by the `open_grid_harbor run` command (cli.py) and main.py. Each
circuit is handled by the functions in pipeline.py; this module finds the
circuit folders, sets up logging and reports a summary.
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

from loguru import logger

from open_grid_harbor.conversion_warnings import (
    pop_ambiguous_capacitor_controls,
    pop_disabled_regulator_phases,
)
from open_grid_harbor.log_sections import SectionedLog
from open_grid_harbor.pipeline import (
    convert_one,
    resolve_source_file,
    run_powerflow_pipeline,
    validate_conversion_one,
)


# ─── logging setup ─────────────────────────────────────────────────────────


def _setup_logging(log_file: Path) -> None:
    logger.remove()
    # Reconfigure stdout to UTF-8 so Unicode in log messages doesn't crash on
    # Windows where the default console encoding is cp1252.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    fmt = "{time:HH:mm:ss} | {level: <8} | {message}"
    logger.add(sys.stdout, level="INFO", format=fmt, colorize=False)
    logger.add(
        log_file,
        level="DEBUG",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {message}",
        rotation="10 MB",
        encoding="utf-8",
    )


# ─── multi-circuit runner ──────────────────────────────────────────────────


def _iter_input_folders(input_root: Path):
    """Yield (name, path) for every folder that has a Network.txt file —
    input_root itself if it directly has one, otherwise each of its
    immediate sub-folders that do. The lookup is tolerant of case (e.g.
    "network.txt"), same as convert_one's own file lookup, so a folder isn't silently skipped just because its CYME export
    used different casing than what a given circuit happens to use.

    Ordered smallest-to-largest by Network.txt's own file size — a cheap,
    always-available stand-in for circuit size (actual bus/section counts
    would mean parsing every file up front just to decide run order) — so a
    multi-circuit run works through fast, small circuits first and hits any
    largest-circuit slowness/failures last rather than first. Folder name is
    just a tiebreaker for a deterministic order between same-sized files.
    """
    if resolve_source_file(input_root, "Network.txt").exists():
        yield input_root.name, input_root
        return

    candidates: list[tuple[str, Path, int]] = []
    for folder in input_root.iterdir():
        if not folder.is_dir():
            continue
        network_file = resolve_source_file(folder, "Network.txt")
        if network_file.exists():
            candidates.append((folder.name, folder, network_file.stat().st_size))

    candidates.sort(key=lambda candidate: (candidate[2], candidate[0]))
    for name, folder, _size in candidates:
        yield name, folder


def _skipped_parent_folders(input_root: Path) -> list[Path]:
    """Sub-folders of input_root that are not circuits themselves but contain
    some, which _iter_input_folders does not descend into."""
    if resolve_source_file(input_root, "Network.txt").exists():
        return []
    return [
        folder
        for folder in sorted(input_root.iterdir())
        if folder.is_dir()
        and not resolve_source_file(folder, "Network.txt").exists()
        and any(_iter_input_folders(folder))
    ]


def _iter_opendss_folders(input_root: Path):
    """Yield (name, path) for every folder that already contains a
    converted OpenDSS model (Master.dss) — input_root itself if it
    directly has one, otherwise each of its immediate sub-folders that do.

    Mirrors _iter_input_folders' discovery shape but keyed on Master.dss
    instead of Network.txt, since power-flow-only mode's input is an
    already-converted OpenDSS project, not raw CYME source.
    """
    if (input_root / "Master.dss").exists():
        yield input_root.name, input_root
        return
    for folder in sorted(input_root.iterdir()):
        if folder.is_dir() and (folder / "Master.dss").exists():
            yield folder.name, folder


def run(
    input_root: Path,
    output_root: Path,
    validate: bool = True,
    powerflow: bool = True,
) -> int:
    """
    Convert, optionally validate, and optionally run a power-flow summary
    for every circuit under input_root.

    Returns the number of circuits that failed.
    """
    folders = list(_iter_input_folders(input_root))
    skipped = _skipped_parent_folders(input_root)
    for folder in skipped:
        logger.warning(f'Skipped {folder.name}: its models are one level deeper. Run: -i "{folder}"')
    if not folders:
        logger.error(
            f"No CYME model found: {input_root} and its immediate sub-folders "
            "have no Network.txt"
        )
        return 1

    successes: list[str] = []
    failures: list[str] = []
    ambiguous_capacitor_controls: list[tuple[str, str, str]] = []
    disabled_regulator_phases: list[tuple[str, str, str]] = []

    for name, source_path in folders:
        output_path = output_root / f"{name}_dss"
        output_path.mkdir(parents=True, exist_ok=True)

        logger.info("=" * 60)
        logger.info(f"Circuit: {name}")

        # Groups this circuit's log output into named sections
        # (CONVERSION / CONVERSION VALIDATION / SOLVER / POWERFLOW
        # VALIDATION) plus a cross-cutting WARNINGS bucket, rendered
        # to output_path/run_log.txt below. Also feeds the WARNINGS tail of
        # validation_report.txt / powerflow_validation_report.txt (see
        # pipeline.validate_conversion_one / run_powerflow_pipeline).
        section_log = SectionedLog()
        conversion_result = None
        pf_result = None

        try:
            with section_log.section("CONVERSION"):
                convert_one(source_path, output_path)
        except Exception:
            logger.error(f"  Conversion FAILED for {name}")
            logger.error(traceback.format_exc())
            failures.append(name)
            pop_ambiguous_capacitor_controls()  # discard partial state from the failed circuit
            pop_disabled_regulator_phases()  # discard partial state from the failed circuit
            section_log.close()
            continue

        for capacitor_name, reason in pop_ambiguous_capacitor_controls():
            ambiguous_capacitor_controls.append((name, capacitor_name, reason))
        for regulator_name, reason in pop_disabled_regulator_phases():
            disabled_regulator_phases.append((name, regulator_name, reason))

        if validate:
            try:
                with section_log.section("CONVERSION VALIDATION"):
                    conversion_result = validate_conversion_one(
                        source_path, output_path, sectioned_log=section_log
                    )
            except Exception:
                logger.warning(f"  Validation step raised an exception for {name}")
                logger.warning(traceback.format_exc())
                # Validation errors don't count as conversion failures

        if powerflow:
            try:
                pf_result = run_powerflow_pipeline(
                    output_path,
                    conversion_result=conversion_result,
                    sectioned_log=section_log,
                    source_path=source_path,
                )
            except Exception:
                logger.warning(f"  Power flow pipeline raised an exception for {name}")
                logger.warning(traceback.format_exc())
                # Power flow errors don't count as conversion failures

        section_log.close()
        run_log_path = output_path / "run_log.txt"
        run_log_path.write_text(
            section_log.render(["CONVERSION", "CONVERSION VALIDATION", "SOLVER", "POWERFLOW VALIDATION"]),
            encoding="utf-8",
        )

        if pf_result is not None and pf_result.solve_error:
            logger.warning(f"  Power flow solve failed for {name}: {pf_result.solve_error}")

        successes.append(name)

    # ── Final summary ─────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("CONVERSION SUMMARY")
    logger.info(f"  Succeeded: {len(successes)}")
    for n in successes:
        logger.info(f"    OK   {n}")
    if failures:
        logger.error(f"  Failed: {len(failures)}")
        for n in failures:
            logger.error(f"    FAIL {n}")
    if skipped:
        logger.warning(
            f"  Skipped (models one level deeper): {', '.join(folder.name for folder in skipped)}"
        )
    _log_ambiguous_capacitor_controls(ambiguous_capacitor_controls)
    _log_disabled_regulator_phases(disabled_regulator_phases)

    return len(failures)


def run_powerflow_only(input_root: Path) -> int:
    """
    Solve an already-converted OpenDSS model (or every such model directly
    under input_root) and write power-flow outputs, without running
    conversion or conversion validation.

    For each folder found (see _iter_opendss_folders): solves Master.dss and
    writes the power-flow summary workbooks plus powerflow_validation_report.txt
    (pipeline.run_powerflow_pipeline — same as step 4 of run()), and
    renders a SOLVER / POWERFLOW VALIDATION / WARNINGS run_log.txt —
    all written in place inside that folder.

    Returns the number of folders that failed outright (Master.dss present
    but the pipeline itself raised — a solver non-convergence is not a
    failure here, since run_powerflow_pipeline always captures that as
    PowerflowPipelineResult.solve_error rather than raising).
    """
    folders = list(_iter_opendss_folders(input_root))
    if not folders:
        logger.error(f"No converted OpenDSS folders (with Master.dss) found under {input_root}")
        return 1

    successes: list[str] = []
    failures: list[str] = []

    for name, output_path in folders:
        logger.info("=" * 60)
        logger.info(f"Circuit: {name}")

        section_log = SectionedLog()
        pf_result = None

        try:
            pf_result = run_powerflow_pipeline(output_path, sectioned_log=section_log)
        except Exception:
            logger.error(f"  Power flow FAILED for {name}")
            logger.error(traceback.format_exc())
            failures.append(name)
            section_log.close()
            continue

        section_log.close()
        run_log_path = output_path / "run_log.txt"
        run_log_path.write_text(
            section_log.render(["SOLVER", "POWERFLOW VALIDATION"]),
            encoding="utf-8",
        )

        if pf_result is not None and pf_result.solve_error:
            logger.warning(f"  Power flow solve failed for {name}: {pf_result.solve_error}")

        successes.append(name)

    logger.info("=" * 60)
    logger.info("POWER FLOW SUMMARY")
    logger.info(f"  Succeeded: {len(successes)}")
    for n in successes:
        logger.info(f"    OK   {n}")
    if failures:
        logger.error(f"  Failed: {len(failures)}")
        for n in failures:
            logger.error(f"    FAIL {n}")

    return len(failures)


def _log_ambiguous_capacitor_controls(entries: list[tuple[str, str, str]]) -> None:
    if not entries:
        return
    logger.warning(
        f"  Capacitor controllers disabled (ambiguous ControllingPhase): {len(entries)}"
    )
    for circuit, capacitor_name, reason in entries:
        logger.warning(f"    DISABLED {capacitor_name} ({circuit}) - {reason}")


def _log_disabled_regulator_phases(entries: list[tuple[str, str, str]]) -> None:
    if not entries:
        return
    logger.warning(f"  Regulator controllers disabled (not in CYME PhaseON): {len(entries)}")
    for circuit, regulator_name, reason in entries:
        logger.warning(f"    DISABLED {regulator_name} ({circuit}) - {reason}")


# ─── entry point ───────────────────────────────────────────────────────────


def execute(
    input_root: Path,
    output_root: Path,
    validate: bool = True,
    powerflow: bool = True,
    powerflow_only: bool = False,
    log_file: Path | None = None,
) -> int:
    """
    Set up logging and run the batch described by the command-line options.

    Returns the process exit code: the number of circuits that failed.
    """
    input_root = input_root.resolve()
    output_root = output_root.resolve()

    if not input_root.is_dir():
        print(f"ERROR: input root does not exist: {input_root}", file=sys.stderr)
        return 1

    output_root.mkdir(parents=True, exist_ok=True)
    log_file = log_file or (output_root / "conversion.log")
    _setup_logging(log_file)

    if powerflow_only:
        logger.info("OpenDSS power flow (conversion skipped)")
        logger.info(f"  input  : {input_root}")
        logger.info(f"  log    : {log_file}")
        return run_powerflow_only(input_root)

    logger.info("CYME → OpenDSS conversion")
    logger.info(f"  input     : {input_root}")
    logger.info(f"  output    : {output_root}")
    logger.info(f"  validate  : {validate}")
    logger.info(f"  powerflow : {powerflow}")
    logger.info(f"  log       : {log_file}")
    return run(input_root, output_root, validate=validate, powerflow=powerflow)
