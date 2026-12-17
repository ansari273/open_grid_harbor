"""Regression tests for the Buscoords/LatLongCoords/SetBusXY replay
mechanism (open_grid_harbor.powerflow._find_bus_coord_commands,
_sanitize_dss_lines, reapply_bus_coords, redirect_and_solve).

A real-world uploaded circuit (fredericksburg/42407) placed
`LatLongCoords latlong_coords.dss` before its own `Calcvoltagebases` line
and never called `Solve` itself at all. Verified directly against a live
altdss engine: Buscoords/LatLongCoords/SetBusXY silently fail to attach
coordinates to any bus (Bus.CoordDefined stays False, X/Y stay 0) unless
the bus list has already been finalized by Calcvoltagebases or Solve —
with no error from OpenDSS or altdss either way. redirect_and_solve exists
to paper over exactly this by stripping the coordinate command out of a
scratch copy, solving cleanly, then replaying it — but only for commands
_find_bus_coord_commands/_sanitize_dss_lines actually recognize.
`_BUSCOORDS_COMMAND_RE` used to match only "buscoords", so a
"LatLongCoords" line was never stripped (ran too early, in its original,
too-early position) nor replayed (found nothing to replay) — every bus in
that circuit came out with dummy (0, 0) coordinates and the graph fell
back to a schematic layout, with no error anywhere to point at why.
"""

from __future__ import annotations

from pathlib import Path

from open_grid_harbor.powerflow import (
    _find_bus_coord_commands,
    _sanitize_dss_lines,
    redirect_and_solve,
)


def _write_foreign_circuit(tmp_path: Path, coord_command: str) -> Path:
    """A tiny stand-in for the fredericksburg/42407 shape: the bus
    coordinate command sits before Calcvoltagebases, and there's no Solve
    in the file at all — the caller (redirect_and_solve) supplies it
    externally, same as run_powerflow_pipeline/build_graph_json do.
    """
    coords_path = tmp_path / "coords.dss"
    coords_path.write_text("bus1, -77.5, 38.3\nbus2, -77.4, 38.4\n", encoding="utf-8")

    master_path = tmp_path / "Master.dss"
    master_path.write_text(
        "Clear\n"
        "New Circuit.test basekv=4.16 bus1=bus1\n"
        "New Line.line1 Bus1=bus1 Bus2=bus2 Length=1\n"
        f"{coord_command} coords.dss\n"
        "Set earthmodel=Carson\n"
        "Calcvoltagebases\n",
        encoding="utf-8",
    )
    return master_path


def test_find_bus_coord_commands_recognizes_latlongcoords(tmp_path):
    master_path = _write_foreign_circuit(tmp_path, "LatLongCoords")

    commands = _find_bus_coord_commands(master_path)

    assert len(commands) == 1
    assert commands[0].startswith('LatLongCoords "')
    assert commands[0].endswith('coords.dss"')


def test_sanitize_dss_lines_comments_out_latlongcoords():
    text = "Clear\nNew Circuit.test basekv=4.16 bus1=bus1\nLatLongCoords coords.dss\nSolve\n"

    sanitized, changed = _sanitize_dss_lines(text)

    assert changed is True
    assert "! LatLongCoords coords.dss" in sanitized
    assert "\nLatLongCoords coords.dss\n" not in sanitized


def test_redirect_and_solve_applies_latlongcoords_declared_before_calcvoltagebases(tmp_path):
    master_path = _write_foreign_circuit(tmp_path, "LatLongCoords")

    pf_engine = redirect_and_solve(master_path)

    assert bool(pf_engine.Solution.Converged) is True
    bus1, bus2 = pf_engine.Bus["bus1"], pf_engine.Bus["bus2"]
    assert bus1.CoordDefined is True
    assert bus2.CoordDefined is True
    # LatLongCoords stores lat,long columns into Bus.X,Bus.Y in that order —
    # the opposite of Buscoords' x,y.
    assert (bus1.X, bus1.Y) == (38.3, -77.5)
    assert (bus2.X, bus2.Y) == (38.4, -77.4)


def test_redirect_and_solve_still_applies_buscoords_declared_before_calcvoltagebases(tmp_path):
    """Same defect, the already-recognized keyword — guards against a
    future refactor narrowing _BUSCOORDS_COMMAND_RE back down and only
    fixing LatLongCoords.
    """
    master_path = _write_foreign_circuit(tmp_path, "Buscoords")

    pf_engine = redirect_and_solve(master_path)

    bus1, bus2 = pf_engine.Bus["bus1"], pf_engine.Bus["bus2"]
    assert bus1.CoordDefined is True
    assert (bus1.X, bus1.Y) == (-77.5, 38.3)
