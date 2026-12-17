"""Post-conversion power-flow summary export.

Solves the converted OpenDSS model once (``solve_master``) and writes
per-circuit CSV summaries (loads, bus voltages, PV/solar output, PQ flow by
asset, load/PV mismatches against their rated values, and a per-circuit grid
summary — one row per Vsource, see _trace_circuit_ids) into the circuit's
output DSS folder from that same solved engine —
``open_grid_harbor.validation.dss_validator.validate_powerflow`` reuses the
same engine for its convergence/mismatch/topology checks rather than solving
the model a second time.
"""

from __future__ import annotations

import math
import re
import shutil
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, NamedTuple, Optional

import numpy as np
import pandas as pd
from altdss import altdss
from loguru import logger

from open_grid_harbor.constants import SOLVER_MAX_CONTROL_ITER, SOLVER_MAX_ITERATIONS
from open_grid_harbor.validation.graph_validator import _bus_name, _phases_from_bus_spec

LOAD_KW_THRESHOLD = 0.05
LOAD_KVAR_THRESHOLD = 0.10
PV_PMPP_THRESHOLD = 0.05

SQRT3 = 3**0.5
# (phase_x, phase_y) triplets for the three line-to-line pairs AB/BC/CA.
LL_PHASE_PAIRS = ((1, 2), (2, 3), (3, 1))

# Explicit column lists so a circuit with zero loads/PVSystems/etc. still
# writes a CSV with a header row instead of a blank, unparseable file.
_LOAD_COLUMNS = ["converged", "Load", "Bus", "1", "2", "3", "kW", "kvar", "P", "Q"]
_VOLTAGE_COLUMNS = [
    "converged",
    "circuit_id",
    "Bus",
    "base_kv",
    "vph1_abs",
    "vph2_abs",
    "vph3_abs",
    "vph1_angle",
    "vph2_angle",
    "vph3_angle",
    "vll12_abs",
    "vll23_abs",
    "vll31_abs",
    "vmin_pu",
    "vmax_pu",
]
_PV_COLUMNS = ["converged", "PVSystem", "Bus", "1", "2", "3", "Pmpp", "kVA", "P", "Q"]
_POWER_COLUMNS = [
    "converged",
    "circuit_id",
    "asset_id",
    "asset_type",
    "from_bus",
    "to_bus",
    "p1",
    "p2",
    "p3",
    "q1",
    "q2",
    "q3",
    "kva1",
    "kva2",
    "kva3",
    "i1",
    "i2",
    "i3",
    "i1_angle",
    "i2_angle",
    "i3_angle",
    "max_rating_amps",
    "kva_total",
    "kva_rating_total",
]

_LOOP_COLUMNS = ["loop_id", "position", "bus"]
_ISOLATED_BUS_COLUMNS = ["bus", "reason"]
_PHASE_COVERAGE_COLUMNS = [
    "asset",
    "asset_type",
    "bus",
    "issue_type",
    "phases_problem",
    "phases_reference",
    "message",
]

_ASSET_INVENTORY_COLUMNS = [
    "Asset",
    "Type",
    "From",
    "To",
    "circuit_id",
    "Phasing",
    "connection",
    "length(ft/m)",
    "amp_rating",
    "kva_rating",
    "kw_rating",
    "kvar_rating",
    "status",
    "base_kv",
    "min_voltage",
    "max_voltage",
]

# OpenDSS Line.Units values -> meters, for the length(ft/m) column (always
# reported in both units regardless of which one the line was authored in).
_LENGTH_UNIT_TO_METERS = {
    "mi": 1609.344,
    "kft": 304.8,
    "km": 1000.0,
    "m": 1.0,
    "ft": 0.3048,
    "in": 0.0254,
    "cm": 0.01,
}
_METERS_TO_FT = 1 / 0.3048


_ASSET_COUNT_CLASSES = (
    "Transformer",
    "RegControl",
    "Load",
    "Capacitor",
    "Reactor",
    "PVSystem",
    "Storage",
    "Fuse",
    "Recloser",
)


class PowerFlowSummary(NamedTuple):
    """Every *_rows field is JSON-safe: each value is a native str, bool,
    int, float, or None — no numpy scalars, no NaN/Infinity (which
    `json.dumps` would emit as bare `NaN`/`Infinity` tokens, not valid JSON,
    and unparseable by strict JSON parsers).

    voltage_rows/power_rows/inventory_rows can be joined by Bus/asset_id.

    All seven *_rows fields feed excel_export.write_powerflow_excel_workbooks
    — this function itself does no file writing (see its own docstring);
    that split lets the same computed rows serve both Python callers and
    the xlsx sheets without solving/computing anything twice.
    """

    converged: bool
    voltage_rows: list[dict[str, Any]]
    power_rows: list[dict[str, Any]]
    inventory_rows: list[dict[str, Any]]
    load_rows: list[dict[str, Any]]
    pv_rows: list[dict[str, Any]]
    load_mismatch_rows: list[dict[str, Any]]
    pv_mismatch_rows: list[dict[str, Any]]
    zero_kw_load_rows: list[dict[str, Any]]


def _json_safe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, (np.floating, float)):
        as_float = float(value)
        return as_float if math.isfinite(as_float) else None
    return value


def _json_safe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: _json_safe(value) for key, value in row.items()} for row in rows]


def _phase_conductor_indices(node_order) -> dict[int, int]:
    """Phase number (1/2/3) -> index into this element's own Powers()/
    Currents() array (NodeOrder() is a flat, parallel array: the node/phase
    number of each conductor of each terminal, terminal 1's conductors
    listed before terminal 2's).

    Keeping only the FIRST index seen per phase reproduces, for free, the
    same "prefer the from-terminal, fall back to a later one" behavior a
    two-winding transformer/regulator needs — e.g. a delta secondary
    spanning nodes .2.3 fed from a wye primary tap on .2 alone — since
    terminal 1's own entries always come first in NodeOrder().

    Reading the resolved phase assignment directly off the compiled element
    like this (rather than parsing digits out of its Bus1/Bus2 text) is
    what makes this correct regardless of whether the source model wrote
    an explicit `.1.2.3` suffix or relied on OpenDSS's implicit "all
    phases in Nodes order" default when none is given — both are valid,
    common syntax (e.g. the IEEE 123-bus test circuit's own source is
    written as plain `Bus1=150`), and the implicit form was previously
    silently reported as zero power on every phase, since there were no
    digits after a bus name with no dot in it at all to parse.
    """
    indices: dict[int, int] = {}
    for i, node in enumerate(node_order):
        node = int(node)
        if node not in indices:
            indices[node] = i
    return indices


def regulator_transformer_names(pf_engine) -> set[str]:
    """Names (lowercased) of every Transformer that has a RegControl controlling
    it. OpenDSS has no native "regulator" class — a CYME voltage regulator is
    written as a plain Transformer plus a RegControl referencing it
    (writers/opendss/components/distribution_regulator.py), so this is the
    only way to tell a regulator-derived transformer apart from a plain
    distribution transformer once both are just `Transformer` objects in the
    compiled model. Lowercased since OpenDSS names are case-insensitive.
    """
    return {rc.Transformer_str.lower() for rc in pf_engine.RegControl if rc.Transformer_str}


# Each of these is written as a plain `New Line.<name> ... Switch=True ...`
# (writers/opendss/components/*) — OpenDSS has no native Fuse/Recloser/Switch
# branch object, so unlike a regulator's RegControl there's no compiled-model
# property that says what a given Line actually is. The only signal left is
# which of these three files the writer put it in, one per CYME source
# device category (dss_validator.py's _ASSET_COVERAGE_DEVICE_FILES uses this
# exact same file-identifies-category convention for its own coverage check).
_LINE_DEVICE_FILES = (
    ("Fuses.dss", "Fuse"),
    ("Reclosers.dss", "Recloser"),
    ("Switches.dss", "Switch"),
)


def line_device_types(output_path: Path) -> dict[str, str]:
    """Maps lowercased Line name -> "Fuse"/"Recloser"/"Switch" for every Line
    declared in one of _LINE_DEVICE_FILES. A Line not present in any of them
    (plain Lines.dss line/cable segments) has no entry — callers should fall
    back to the OpenDSS class name ("Line") for those.
    """
    device_types: dict[str, str] = {}
    for filename, device_type in _LINE_DEVICE_FILES:
        path = output_path / filename
        if not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.strip()
            if not stripped.lower().startswith("new line."):
                continue
            name_token = stripped.split(None, 2)[1]  # "Line.<name>"
            name = name_token.split(".", 1)[1] if "." in name_token else name_token
            device_types[name.lower()] = device_type
    return device_types


_REDIRECT_COMMAND_RE = re.compile(r"^(?:redirect|compile)\s+(.+)$", re.IGNORECASE)
# LatLongCoords is a distinct, real altdss/OpenDSS command (verified against
# a live engine — it raises its own "Bus Coordinate file" error on a missing
# file, same family as Buscoords) that some foreign/uploaded projects use
# instead of Buscoords for the same purpose: bulk-loading bus coordinates
# from a file. Bus.X/Bus.Y/Bus.CoordDefined never reflect it unless it's
# recognized here alongside Buscoords — see _find_bus_coord_commands.
_BUSCOORDS_COMMAND_RE = re.compile(r"^(buscoords|latlongcoords)\s+(.+)$", re.IGNORECASE)
_SETBUSXY_COMMAND_RE = re.compile(r"^setbusxy\s", re.IGNORECASE)
# Show/Plot/Visualize each open an interactive viewer window and block
# waiting for a human to close it — completely normal in a Master.dss
# someone runs by hand in the OpenDSS GUI, but fatal to this driver's
# headless pipeline: verified directly, one of these left in a
# hand-edited Master.dss launches an external viewer process that this
# driver never closes, which then holds the scratch directory's files
# open and makes its later cleanup fail with a PermissionError — reported
# as a solve failure even though the model itself had already solved
# successfully by that point.
_INTERACTIVE_COMMAND_RE = re.compile(r"^(show|plot|visualize)\b", re.IGNORECASE)


# OpenDSS accepts any of these matching-pair delimiters around a filename
# argument (`Compile [Master_ckt7.dss]` is real, current syntax in the EPRI
# ckt7 reference circuit, not just a quoted string) — stripping only quotes
# left a bracket-delimited target looking "missing" and silently un-followed.
_MATCHING_DELIMITERS = {'"': '"', "'": "'", "[": "]", "{": "}"}


def _strip_delimiters(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and _MATCHING_DELIMITERS.get(token[0]) == token[-1]:
        return token[1:-1]
    return token


def _find_bus_coord_commands(dss_path: Path, _visited: Optional[set[Path]] = None) -> list[str]:
    """Every `Buscoords <file>`/`LatLongCoords <file>`/`SetBusXY ...` command
    reachable from dss_path, found by following its own `Redirect`/`Compile`
    chain recursively — a bus coordinate command can live directly in
    Master.dss (this driver's own writer) or in any file it (transitively)
    redirects to (a hand-authored/foreign DSS model, e.g. a per-feeder
    sub-master).

    Each returned command is a self-contained string ready to replay later:
    a `Buscoords <file>`/`LatLongCoords <file>` line has its file argument
    resolved to an absolute path (relative to the directory of the file the
    command was found in, matching OpenDSS's own Redirect/Compile/Buscoords
    path resolution) and is replayed with its original keyword — the two
    read the same columns in opposite axis order, so replaying one as the other would
    silently transpose every coordinate; a `SetBusXY <bus> <x> <y> ...` line
    references buses by name, not a path, so it's returned unchanged.

    See solve_master for why these need
    replaying at all: verified directly against a live altdss engine, none
    of Buscoords/LatLongCoords/SetBusXY actually take effect (Bus.X/Bus.Y/
    Bus.CoordDefined stay unset) unless run *after* a Solve. This driver's
    own writer already places its `Solve`/`redirect BusCoords.dss` pair in
    that order inside Master.dss itself (writers/opendss/write.py's
    _write_base_master), so a driver-generated project's coordinates take
    effect during the initial Redirect and this replay is a no-op for it;
    it's a foreign/hand-authored master — with no in-file Solve at all,
    relying entirely on this driver's own external
    `pf_engine.Solution.Solve()` call — whose earlier-declared coordinate
    command silently never takes effect without this replay, with no error
    from OpenDSS or altdss either way.
    """
    visited = _visited if _visited is not None else set()
    resolved = dss_path.resolve()
    if resolved in visited or not resolved.exists():
        return []
    visited.add(resolved)

    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    commands: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.split("!", 1)[0].split("//", 1)[0].strip()
        if not line:
            continue
        if _SETBUSXY_COMMAND_RE.match(line):
            commands.append(line)
            continue
        buscoords_match = _BUSCOORDS_COMMAND_RE.match(line)
        if buscoords_match:
            keyword, filename = buscoords_match.groups()
            target = resolved.parent / _strip_delimiters(filename)
            # Replay with the same keyword the source file used — Buscoords
            # and LatLongCoords read the same x,y columns in the opposite
            # order (see _read_bus_coords), so normalizing to one or the
            # other here would silently transpose the coordinates.
            commands.append(f'{keyword} "{target}"')
            continue
        redirect_match = _REDIRECT_COMMAND_RE.match(line)
        if redirect_match:
            target = resolved.parent / _strip_delimiters(redirect_match.group(1))
            commands.extend(_find_bus_coord_commands(target, visited))

    return commands


def reapply_bus_coords(pf_engine: Any, master_path: Path) -> None:
    """Replay every Buscoords/LatLongCoords/SetBusXY command found in
    master_path's own Redirect/Compile chain (see _find_bus_coord_commands)
    against an already-solved pf_engine.

    Safe (and cheap) to call unconditionally, whether or not the first pass
    actually dropped anything — every bus that will ever exist in the model
    definitely exists by the time the caller's Solve() has returned, so
    reapplying the same coordinates a second time is a harmless no-op where
    the first pass already succeeded, and recovers whatever it silently
    dropped where it didn't.
    """
    for command in _find_bus_coord_commands(master_path):
        pf_engine(command)


def _sanitize_dss_lines(text: str) -> tuple[str, bool]:
    """text with every Buscoords/LatLongCoords/SetBusXY line, and every
    interactive Show/Plot/Visualize line, commented out — and whether
    anything was actually commented out.

    Bus coordinate commands (see redirect_and_solve for the full picture):
    a `SetBusXY <bus> ...` referencing a bus that doesn't exist yet doesn't
    just fail to set that one coordinate — verified directly against
    altdss — it raises, and aborts everything else still to come in the
    same command block: every later Line/Transformer/Load, and Solve
    itself, silently never run at all. `Buscoords`/`LatLongCoords <file>` is
    more forgiving (missed buses are silently skipped rather than raising),
    but is commented out here too for the same "defer to a replay once
    everything is guaranteed to exist" treatment as SetBusXY (see
    reapply_bus_coords), rather than relying on two different recovery
    strategies.

    Show/Plot/Visualize (see _INTERACTIVE_COMMAND_RE) are commented out
    for a different reason: they don't fail, they *hang* — left running,
    waiting on a human who's never coming in this driver's automated
    pipeline, holding the scratch copy's files open under it until this
    driver's own cleanup fails with an unrelated-looking PermissionError.
    """
    changed = False
    out_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.split("!", 1)[0].split("//", 1)[0].strip()
        if (
            _SETBUSXY_COMMAND_RE.match(line)
            or _BUSCOORDS_COMMAND_RE.match(line)
            or _INTERACTIVE_COMMAND_RE.match(line)
        ):
            out_lines.append("! " + raw_line)
            changed = True
        else:
            out_lines.append(raw_line)
    return "\n".join(out_lines), changed


def redirect_and_solve(master_path: Path, load_mult: float = 1.0) -> Any:
    """Load and solve master_path (and everything it Redirects/Compiles
    into, recursively) on a fresh altdss context, immune to a
    Buscoords/SetBusXY command aborting the load whenever it's declared
    before every bus it references has actually been created (a common
    ordering in hand-authored/foreign DSS models — this driver's own writer
    always puts BusCoords.dss last, but nothing requires that of a project
    this driver didn't itself write).

    ``load_mult`` is OpenDSS's own circuit-wide load multiplier (``Set
    LoadMult=``) — issued once the whole model has been read in but before
    Solve, same placement OpenDSS itself expects it in. Lets a caller scale
    every load in the circuit uniformly (see solve_master) without editing
    the model; defaults to 1.0 (no scaling).

    Also raises MaxIterations/MaxControlIter to SOLVER_MAX_ITERATIONS/
    SOLVER_MAX_CONTROL_ITER (open_grid_harbor.constants) before solving —
    OpenDSS's own defaults are tuned for small, well-conditioned circuits and
    can leave a real, hand-authored feeder reporting DID NOT CONVERGE even
    though a solution exists (observed directly: a poorly-conditioned
    zero-sequence reference from a floating delta-delta regulator bank
    needed ~25 Newton-Raphson iterations to settle, well past OpenDSS's
    default MaxIterations=15).

    Solves a scratch copy of master_path's whole project directory with
    every Buscoords/SetBusXY line, and every interactive Show/Plot/
    Visualize line, commented out first (see _sanitize_dss_lines) —
    guaranteeing every element gets created and the model solves
    regardless of where the original placed its coordinate commands, and
    that this driver's own headless solve never hangs behind (and then
    fails cleanup on) a viewer window nobody's there to close — then
    replays the real coordinate commands, found in the unmodified
    master_path, once every bus the model will ever have is guaranteed to
    exist (see reapply_bus_coords). Show/Plot/Visualize are simply dropped,
    not replayed — there's nothing to defer them to.

    A full directory copy (rather than e.g. inlining the whole
    Redirect/Compile chain into one in-memory command block) is
    deliberate: it's the only way to guarantee every *other* kind of
    relative-path reference in the project — a nested file's own further
    Redirect/Compile targets, but just as easily an unrelated property
    value like a LoadShape's `mult=(file=...)` — still resolves exactly as
    OpenDSS's own engine would natively resolve it (relative to whichever
    file is actually being read), without this driver having to
    special-case every DSS construct that can embed a relative path. Only
    the command patterns _sanitize_dss_lines matches are special-cased,
    and only by commenting them out in place — everything else about the
    project's own directory layout, and the engine's own file-reading/
    path-resolution behavior, is untouched.
    """
    with tempfile.TemporaryDirectory(prefix="open_grid_harbor_solve_") as scratch_dir:
        scratch_root = Path(scratch_dir) / "project"
        shutil.copytree(master_path.parent, scratch_root)
        for dss_file in scratch_root.rglob("*"):
            if dss_file.suffix.lower() != ".dss" or not dss_file.is_file():
                continue
            text = dss_file.read_text(encoding="utf-8", errors="replace")
            sanitized, changed = _sanitize_dss_lines(text)
            if changed:
                dss_file.write_text(sanitized, encoding="utf-8")

        pf_engine = altdss.NewContext()
        pf_engine("Clear")
        pf_engine(f'Redirect "{scratch_root / master_path.name}"')
        pf_engine(f"Set LoadMult={load_mult}")
        pf_engine(f"Set MaxIterations={SOLVER_MAX_ITERATIONS}")
        pf_engine(f"Set MaxControlIter={SOLVER_MAX_CONTROL_ITER}")
        pf_engine.Solution.Solve()

    reapply_bus_coords(pf_engine, master_path)
    return pf_engine


def element_by_name(batch) -> dict[str, Any]:
    """Lowercased element name -> element object, for reverse lookups
    against a result row's name (OpenDSS names are
    case-insensitive, and the asset inventory keys off lowercased names).
    """
    return {a.Name.lower(): a for a in batch}


def transformer_specs(t) -> dict[str, Any]:
    return {
        "windings": t.Windings,
        "connections": list(t.Conns_str),
        "voltage_ratings_kv": [float(v) for v in t.kVs],
        "kva_ratings": [float(v) for v in t.kVAs],
    }


def regulator_specs(t, reg_control) -> dict[str, Any]:
    """A regulator's specs are a plain transformer's specs plus the
    RegControl properties that make it a regulator rather than a fixed-ratio
    transformer. reg_control may be None if the RegControl lookup somehow
    misses (shouldn't happen when a caller has already confirmed this
    transformer's name is in regulator_transformer_names, but a
    transformer-only fallback is safer than a crash for a supplementary,
    best-effort field).
    """
    specs = transformer_specs(t)
    if reg_control is not None:
        # RegControl has no direct VMin/VMax property — it regulates around
        # a target (VReg) within a bandwidth (Band), the same v_setpoint ±
        # bandwidth/2 relationship the CYME reader used to derive
        # min_v_limit/max_v_limit when this regulator was first written
        # (readers/cyme/components/distribution_regulator.py:map_controllers).
        v_reg = float(reg_control.VReg)
        band = float(reg_control.Band)
        specs.update(
            {
                "vmin": v_reg - band / 2,
                "vmax": v_reg + band / 2,
                "v_setpoint": v_reg,
                "bandwidth": band,
                "tap_number": reg_control.TapNum,
                "monitored_bus": reg_control.Bus,
                "winding": reg_control.Winding,
            }
        )
    return specs


def line_specs(line) -> dict[str, Any]:
    return {
        "length": float(line.Length),
        "length_units": line.Units_str,
        "rating_amps": float(line.NormAmps),
        "emergency_rating_amps": float(line.EmergAmps),
    }


def capacitor_specs(cap, cap_control) -> dict[str, Any]:
    """cap_control is the CapControl switching this capacitor on/off, or
    None for a fixed (always-on) capacitor — a capacitor has no such
    controller of its own, which is exactly what "fixed" means here, the
    same reverse-lookup-by-reference-property pattern as a regulator's
    RegControl.
    """
    specs: dict[str, Any] = {
        "kvar": [float(v) for v in cap.kvar],
        "connection": cap.Conn_str,
        "switchable": cap_control is not None,
    }
    if cap_control is not None:
        specs.update(
            {
                "control_type": cap_control.Type_str,
                "on_setting": float(cap_control.OnSetting),
                "off_setting": float(cap_control.OffSetting),
            }
        )
    return specs


def reactor_specs(reactor) -> dict[str, Any]:
    return {
        "kvar": float(reactor.kvar),
        "connection": reactor.Conn_str,
    }


def source_specs(vsource) -> dict[str, Any]:
    return {
        "voltage_pu": float(vsource.pu),
        "base_kv": round(float(vsource.BasekV), 2),
        "positive_sequence_impedance_pu": [vsource.puZ1.real, vsource.puZ1.imag],
        "zero_sequence_impedance_pu": [vsource.puZ0.real, vsource.puZ0.imag],
    }


def _phasing(bus_spec: str) -> str:
    """'busname.1.3' -> 'A,C'; no suffix -> 'A,B,C' (OpenDSS's all-phases
    convention) — reuses graph_validator._phases_from_bus_spec rather than
    re-deriving the terminal-digit-to-phase-letter mapping.
    """
    return ",".join(sorted(_phases_from_bus_spec(bus_spec)))


def _switch_is_open(line_element) -> bool:
    """True if any phase of this Switch=True Line is currently open — the
    same IsOpen(terminal, phase) check
    graph_validator.build_grid_graph_from_dss already uses to compute
    is_open_switch.
    """
    num_phases = line_element.NumPhases()
    return any(
        line_element.IsOpen(1, node + 1) or line_element.IsOpen(2, node + 1)
        for node in range(num_phases)
    )


def _inventory_row(
    name: str,
    asset_type: str,
    from_bus: Optional[str],
    to_bus: Optional[str],
    circuit_by_bus: dict[str, str],
) -> dict[str, Any]:
    row: dict[str, Any] = dict.fromkeys(_ASSET_INVENTORY_COLUMNS)
    circuit_id = circuit_by_bus.get(from_bus.lower()) if from_bus else None
    row.update(
        {"Asset": name, "Type": asset_type, "From": from_bus, "To": to_bus, "circuit_id": circuit_id}
    )
    return row


def _r2(value: Any) -> Optional[float]:
    """Round a rating value to 2 decimal places, passing through None."""
    return None if value is None else round(float(value), 2)


def _length_ft_m(length: Optional[float], units: Optional[str]) -> Optional[str]:
    """ "<feet>/<meters>", both rounded to 2 decimals, converted from
    whatever unit the line was authored in — None if the length/units are
    missing or the unit ("none", an unscaled per-unit length) has no
    physical conversion.
    """
    if length is None or not units:
        return None
    factor = _LENGTH_UNIT_TO_METERS.get(units.lower())
    if factor is None:
        return None
    meters = length * factor
    feet = meters * _METERS_TO_FT
    return f"{feet:.2f}/{meters:.2f}"


def _trace_connections(pf_engine: Any, reg_xfmr_names: set[str]) -> dict[str, str]:
    """Maps each bus (lowercased) to the wye/delta connection type in effect
    there, traced downstream from the source ("wye") through the backbone
    Line/Transformer network.

    Only a genuine (non-regulator) Transformer's secondary winding changes
    the connection type — everything else (lines, switches, fuses,
    reclosers, capacitors/reactors, and regulators) passes the upstream
    connection through unchanged. Regulators are Transformer objects too,
    but their own Conns_str is a fixed placeholder rather than real
    equipment data (a voltage regulator doesn't change a feeder's
    delta/wye topology), so they're deliberately excluded from the
    "transformers determine connection" rule here — same reasoning as
    reg_xfmr_names elsewhere. Used for asset types the writers never
    populate a real Conn for (PVSystem, Storage) or where the compiled
    Conns_str isn't meaningful (Regulator, the Line family).

    The adjacency includes Capacitor/Reactor edges (in addition to Line/
    Transformer) for the same reason _trace_circuit_ids does: a regulator
    modeled autotransformer-style commonly wires its two sides together
    with one series reactor per phase rather than a second Transformer
    winding, so a bus reachable only via that reactor jump would otherwise
    never be reached by this walk at all — leaving it (and everything past
    it) defaulting to "wye" wherever a caller looks it up, rather than
    inheriting the real connection traced from upstream.
    """
    downstream: dict[str, list[tuple[str, Optional[str]]]] = {}
    for a in pf_engine.PDElement:
        cls_name = a._cls_name
        if cls_name not in ("Line", "Transformer"):
            continue
        buses = (
            list(a.Buses)
            if hasattr(a, "Buses")
            else [a.Bus1] + ([a.Bus2] if hasattr(a, "Bus2") else [])
        )
        if len(buses) < 2:
            continue
        b1 = _bus_name(buses[0]).lower()
        b2 = _bus_name(buses[1]).lower()
        new_conn = None
        if cls_name == "Transformer" and a.Name.lower() not in reg_xfmr_names:
            conns = list(a.Conns_str)
            if len(conns) > 1 and conns[1]:
                new_conn = conns[1].strip().lower()
        downstream.setdefault(b1, []).append((b2, new_conn))

    for dss_class in (pf_engine.Capacitor, pf_engine.Reactor):
        for a in dss_class:
            b2_spec = getattr(a, "Bus2", None)
            if not a.Bus1 or not b2_spec:
                continue
            b1 = _bus_name(a.Bus1).lower()
            b2 = _bus_name(b2_spec).lower()
            if b1 == b2:
                continue
            downstream.setdefault(b1, []).append((b2, None))
            downstream.setdefault(b2, []).append((b1, None))

    connection_by_bus: dict[str, str] = {}
    queue: deque[str] = deque()
    for src in pf_engine.Vsource:
        src_bus = _bus_name(src.Bus1).lower()
        if src_bus not in connection_by_bus:
            connection_by_bus[src_bus] = "wye"
            queue.append(src_bus)

    while queue:
        bus = queue.popleft()
        current = connection_by_bus[bus]
        for neighbor, new_conn in downstream.get(bus, []):
            if neighbor in connection_by_bus:
                continue
            connection_by_bus[neighbor] = new_conn or current
            queue.append(neighbor)

    return connection_by_bus


def _trace_circuit_ids(pf_engine: Any) -> dict[str, str]:
    """Maps each bus (lowercased) to the Name of the Vsource whose circuit it
    belongs to — one Vsource per real circuit, e.g. a multi-feeder DSS model
    with several `New VSource.<name> ...` entries (one real feeder head
    each) alongside the disabled default `Vsource.source` that a bare `New
    Circuit` statement always creates (see build_powerflow_summary's
    power_elements Enabled filtering for the same disabled-default-source
    pattern) — that disabled source is never used as a BFS root here either,
    so it never claims a bus.

    Two passes, both same BFS shape as _trace_connections:

    Pass 1 (energized-only) traces downstream from every enabled Vsource's
    bus through the backbone Line/Transformer network, stopping at an open
    switch — unlike a wye/delta connection (which doesn't care whether a
    switch happens to be open right now), a normally-open tie switch is
    usually the deliberate electrical boundary between two *different* real
    circuits, so walking through it here would let one circuit's BFS "leak"
    into the other's territory and mislabel a bus that's really the other
    circuit's own.

    Pass 2 (lateral-behind-a-normally-open-switch) then continues the same
    BFS *through* open switches too, but only outward from buses pass 1
    already resolved — so a bus reachable only via one or more open
    switches from a single already-assigned circuit (a lateral that's
    simply switched out right now, not a genuine tie to a second circuit)
    still gets that circuit's id, per request ("no unassigned bus or
    asset... carry the circuit title from the first energized asset if an
    open switch exists"). This can never re-attribute a genuine tie's far
    side, since pass 1 already assigned it to its own source before pass 2
    ever reaches it (the same first-come-first-served precedence used
    within either pass for a closed loop tying two circuits together).

    A bus reachable from more than one source keeps whichever source's BFS
    reaches it first, in either pass. A bus not reachable from *any*
    enabled source at all, by any path (open or closed) — a genuinely
    isolated island, not just switched out — has no entry after both
    passes, i.e. it is reported without a circuit_id.

    The adjacency built below is bidirectional (both b1->b2 and b2->b1),
    even though each edge is only ever added from one element's own
    Bus1/Bus2 pair — OpenDSS has no rule that Bus1 must be the electrically
    upstream terminal, and a real (especially hand-authored, or meshed)
    model routinely has that order flipped for some elements. A
    one-directional adjacency silently stops the BFS at any bus that is
    never any element's Bus2 — reachable in reality, and reported reachable
    by graph_validator.build_grid_graph_from_dss's own plain (inherently
    undirected) nx.Graph, but invisible to a directed walk — leaving it,
    and everything beyond it, with no circuit_id at all: excluded from
    every per-circuit aggregate downstream (voltage extremes, active/
    reactive losses, per-phase power totals, bus/line/asset counts), not
    just miscounted.
    """
    downstream_closed: dict[str, list[str]] = {}
    downstream_all: dict[str, list[str]] = {}
    for a in pf_engine.PDElement:
        cls_name = a._cls_name
        if cls_name not in ("Line", "Transformer"):
            continue
        buses = (
            list(a.Buses)
            if hasattr(a, "Buses")
            else [a.Bus1] + ([a.Bus2] if hasattr(a, "Bus2") else [])
        )
        if len(buses) < 2:
            continue
        b1 = _bus_name(buses[0]).lower()
        b2 = _bus_name(buses[1]).lower()
        downstream_all.setdefault(b1, []).append(b2)
        downstream_all.setdefault(b2, []).append(b1)
        is_open_switch = cls_name == "Line" and getattr(a, "Switch", False) and _switch_is_open(a)
        if not is_open_switch:
            downstream_closed.setdefault(b1, []).append(b2)
            downstream_closed.setdefault(b2, []).append(b1)

    # A Capacitor/Reactor is usually a shunt device (Bus2 left unset, so it
    # defaults to/repeats Bus1) with nothing to trace through — but the
    # rarer *series* case, Bus2 an explicitly different bus, is a real
    # connectivity bridge too, exactly like graph_validator.
    # build_grid_graph_from_dss already treats it (that function's own
    # "Bus2 is a genuinely different bus" branch). A regulator modeled
    # autotransformer-style commonly wires its two sides together with one
    # series reactor per phase rather than a second Transformer winding
    # (the winding's own "far" terminal is instead a same-bus auxiliary
    # node — see graph_validator._add_raw_edge's b1==b2 handling) — this
    # loop used to only ever look at Line/Transformer, so that reactor jump
    # was invisible to it: every bus past it kept a fully solved, non-zero
    # voltage result but no circuit_id at all, which made
    # it look isolated alongside genuinely unreachable buses.
    for dss_class in (pf_engine.Capacitor, pf_engine.Reactor):
        for a in dss_class:
            b2_spec = getattr(a, "Bus2", None)
            if not a.Bus1 or not b2_spec:
                continue
            b1 = _bus_name(a.Bus1).lower()
            b2 = _bus_name(b2_spec).lower()
            if b1 == b2:
                continue
            downstream_all.setdefault(b1, []).append(b2)
            downstream_all.setdefault(b2, []).append(b1)
            downstream_closed.setdefault(b1, []).append(b2)
            downstream_closed.setdefault(b2, []).append(b1)

    circuit_by_bus: dict[str, str] = {}
    queue: deque[str] = deque()
    for src in pf_engine.Vsource:
        if not src.Enabled:
            continue
        src_bus = _bus_name(src.Bus1).lower()
        if src_bus not in circuit_by_bus:
            circuit_by_bus[src_bus] = src.Name
            queue.append(src_bus)

    # Pass 1: energized-only, never crosses an open switch.
    while queue:
        bus = queue.popleft()
        circuit_id = circuit_by_bus[bus]
        for neighbor in downstream_closed.get(bus, []):
            if neighbor in circuit_by_bus:
                continue
            circuit_by_bus[neighbor] = circuit_id
            queue.append(neighbor)

    # Pass 2: re-seed with everything pass 1 already resolved, now allowed
    # to cross open switches too — "if neighbor in circuit_by_bus: continue"
    # below means this can only ever extend *outward* from an
    # already-assigned circuit into still-unassigned territory, never
    # overwrite a bus pass 1 (or an earlier pass-2 step) already claimed for
    # a different circuit.
    queue = deque(circuit_by_bus.keys())
    while queue:
        bus = queue.popleft()
        circuit_id = circuit_by_bus[bus]
        for neighbor in downstream_all.get(bus, []):
            if neighbor in circuit_by_bus:
                continue
            circuit_by_bus[neighbor] = circuit_id
            queue.append(neighbor)

    return circuit_by_bus


def _element_circuit_id(
    a: Any, circuit_by_bus: dict[str, str], pd_element_bus1: dict[str, str]
) -> Optional[str]:
    """Circuit (see _trace_circuit_ids) that element ``a`` belongs to, by
    whichever bus it identifies with: Buses[0]/Bus1 directly for anything
    with terminals of its own (every PDElement, Load, PVSystem, Storage,
    Vsource), or — for a controller with no bus of its own — via the
    PDElement it controls/monitors: a RegControl's Transformer_str, or a
    real Fuse/Recloser control object's MonitoredObj_str (distinct from the
    Line-file-naming-convention "Fuse"/"Recloser" asset_type this module
    derives elsewhere for line_device_types — an externally-authored DSS
    model can have genuine Fuse/Recloser control objects instead, each
    paired with the Line it monitors, e.g. `New Fuse.x MonitoredObj="Line.x"
    ...`). ``pd_element_bus1`` maps every PDElement's own lowercased Name to
    its Bus1/Buses[0], for resolving that reference. None if no bus can be
    determined, or if that bus isn't reachable from any enabled Vsource.
    """
    if hasattr(a, "Buses"):
        bus_spec = list(a.Buses)[0]
    elif hasattr(a, "Bus1"):
        bus_spec = a.Bus1
    else:
        ref = getattr(a, "Transformer_str", None) or getattr(a, "MonitoredObj_str", None)
        ref_name = ref.split(".", 1)[-1].lower() if ref else None
        bus_spec = pd_element_bus1.get(ref_name) if ref_name else None
    if not bus_spec:
        return None
    return circuit_by_bus.get(_bus_name(bus_spec).lower())


def _phase_aware_base_kv(
    ln_base_kv: Optional[float], num_phases: int, connection: Optional[str]
) -> Optional[float]:
    """Line-to-line voltage for any 3-phase (or delta-connected) asset;
    line-to-neutral only for a single-phase, wye-connected asset — per the
    rule requested for asset_inventory.csv's base_kv column, computed from
    the bus's authoritative line-to-neutral kVBase rather than trusting
    each asset's own kV property (writers don't set it consistently across
    asset types).
    """
    if ln_base_kv is None:
        return None
    is_single_phase_wye = num_phases == 1 and (connection or "wye").lower().startswith("wy")
    return _r2(ln_base_kv if is_single_phase_wye else ln_base_kv * SQRT3)


def build_asset_inventory(
    pf_engine: Any,
    output_path: Path,
    reg_xfmr_names: set[str],
    line_devices: dict[str, str],
) -> list[dict[str, Any]]:
    """
    Build the single-row-per-asset nameplate inventory written to
    asset_inventory.csv: phasing, connection, length(ft/m), ratings
    (amp/kVA/kW/kvar, amp and kVA rounded to 2 decimals), connected/
    disconnected (or open/closed, for switches) status, base kV, and
    regulator/capacitor-control min/max voltage settings — static/
    configured properties, as opposed to powerflow_results.csv's solved
    p/q/current values (same first four columns — Asset/Type/From/To — as
    powerflow_results.csv's asset_id/asset_type/from_bus/to_bus, just
    relabeled per this CSV's own convention).

    circuit_id (see _trace_circuit_ids) is the Name of the enabled Vsource
    energizing each row's From bus — one Vsource per real circuit/feeder
    head in a multi-source DSS model.

    base_kv is line-to-line for any 3-phase or delta-connected asset, and
    line-to-neutral only for a single-phase, wye-connected asset (see
    _phase_aware_base_kv), computed from each bus's authoritative kVBase
    rather than each asset's own kV property. connection itself comes from
    the asset's own Conn/Conns_str where the writers populate it with real
    equipment data (Load, Capacitor, Reactor, plain Transformer) and from
    _trace_connections — tracing the wye/delta connection downstream from
    the source through the backbone Line/Transformer network — everywhere
    else (Regulator, PVSystem, Storage, the Line family), since either the
    writer never sets Conn for that class or (for a regulator's Conns_str)
    the compiled value is a fixed placeholder, not real topology.

    Reuses the same true-asset-type detection
    (reg_xfmr_names/line_devices — see regulator_transformer_names/
    line_device_types) and the transformer_specs/regulator_specs/
    line_specs/capacitor_specs/reactor_specs/source_specs builders rather than re-deriving attribute access
    from scratch. Every value comes directly from the loaded altdss object —
    no re-parsing of DSS text beyond what line_devices already does.
    """
    bus_kv_base = {
        name.lower(): kv for name, kv in zip(pf_engine.Bus.Name(), pf_engine.Bus.kVBase())
    }

    def _ln_base_kv(bus_spec: Optional[str]) -> Optional[float]:
        if not bus_spec:
            return None
        kv = bus_kv_base.get(_bus_name(bus_spec).lower())
        return float(kv) if kv is not None else None

    reg_controls = {
        rc.Transformer_str.lower(): rc for rc in pf_engine.RegControl if rc.Transformer_str
    }
    cap_controls = {
        cc.Capacitor_str.lower(): cc for cc in pf_engine.CapControl if cc.Capacitor_str
    }
    # Bus -> "wye"/"delta" in effect there, traced downstream from the
    # source — used for asset types whose own Conn/Conns_str isn't real
    # equipment data (PVSystem, Storage, Regulator, the Line family).
    connection_by_bus = _trace_connections(pf_engine, reg_xfmr_names)

    def _traced_connection(bus_spec: Optional[str]) -> str:
        if not bus_spec:
            return "wye"
        return connection_by_bus.get(_bus_name(bus_spec).lower(), "wye")

    # Bus -> Name of the enabled Vsource (circuit) energizing it — see
    # _trace_circuit_ids. Every row's circuit_id comes from this via its own
    # From bus, including a Source row's (which is itself a BFS root, so it
    # naturally resolves to its own Name when enabled).
    circuit_by_bus = _trace_circuit_ids(pf_engine)

    rows: list[dict[str, Any]] = []

    for a in pf_engine.PDElement:
        cls_name = a._cls_name
        if hasattr(a, "Buses"):
            buses = list(a.Buses)
        else:
            buses = [a.Bus1] + ([a.Bus2] if hasattr(a, "Bus2") else [])
        from_spec = buses[0]
        to_spec = buses[1] if len(buses) > 1 else None
        name_lower = a.Name.lower()
        num_phases = int(a.Phases)

        if cls_name == "Line":
            asset_type = line_devices.get(name_lower, "Line")
        elif cls_name == "Transformer":
            asset_type = "Regulator" if name_lower in reg_xfmr_names else "Transformer"
        else:
            asset_type = cls_name

        row = _inventory_row(
            a.Name,
            asset_type,
            _bus_name(from_spec),
            _bus_name(to_spec) if to_spec else None,
            circuit_by_bus,
        )
        row["Phasing"] = _phasing(from_spec)
        row["status"] = "Connected" if a.Enabled else "Disconnected"

        if cls_name == "Line":
            specs = line_specs(a)
            row["length(ft/m)"] = _length_ft_m(specs["length"], specs["length_units"])
            row["amp_rating"] = _r2(specs["rating_amps"])
            if getattr(a, "Switch", False):
                row["status"] = "Open" if _switch_is_open(a) else "Closed"
            connection = _traced_connection(from_spec)
            row["connection"] = connection
            row["base_kv"] = _phase_aware_base_kv(_ln_base_kv(from_spec), num_phases, connection)

        elif cls_name == "Transformer":
            if asset_type == "Regulator":
                specs = regulator_specs(a, reg_controls.get(name_lower))
                row["min_voltage"] = specs.get("vmin")
                row["max_voltage"] = specs.get("vmax")
                # A regulator's own Conns_str is a fixed placeholder, not
                # real equipment data — a voltage regulator doesn't change
                # a feeder's delta/wye topology, so trace it instead.
                row["connection"] = _traced_connection(from_spec)
            else:
                specs = transformer_specs(a)
                row["connection"] = "/".join(specs["connections"])
            row["kva_rating"] = _r2(specs["kva_ratings"][0]) if specs["kva_ratings"] else None
            row["amp_rating"] = _r2(a.NormAmps)
            # A transformer spans two voltage levels, so a single base_kv
            # doesn't tell the whole story — show every winding's own rated
            # kV instead, e.g. "13.80/4.16".
            row["base_kv"] = "/".join(f"{v:.2f}" for v in specs["voltage_ratings_kv"])

        elif cls_name == "Capacitor":
            cap_control = cap_controls.get(name_lower)
            specs = capacitor_specs(a, cap_control)
            row["connection"] = specs["connection"]
            row["kvar_rating"] = sum(specs["kvar"]) if specs["kvar"] else None
            # An ideal capacitor bank has no real power, so its kVA rating
            # is numerically the same as its total kvar rating.
            row["kva_rating"] = _r2(row["kvar_rating"])
            row["amp_rating"] = _r2(a.NormAmps)
            row["base_kv"] = _phase_aware_base_kv(
                _ln_base_kv(from_spec), num_phases, specs["connection"]
            )
            if cap_control is not None:
                row["min_voltage"] = specs.get("on_setting")
                row["max_voltage"] = specs.get("off_setting")

        elif cls_name == "Reactor":
            specs = reactor_specs(a)
            row["connection"] = specs["connection"]
            row["kvar_rating"] = specs["kvar"]
            row["amp_rating"] = _r2(a.NormAmps)
            row["base_kv"] = _phase_aware_base_kv(
                _ln_base_kv(from_spec), num_phases, specs["connection"]
            )

        rows.append(row)

    for a in pf_engine.Load:
        row = _inventory_row(a.Name, "Load", _bus_name(a.Bus1), None, circuit_by_bus)
        num_phases = int(a.Phases)
        connection = a.Conn_str
        row["Phasing"] = _phasing(a.Bus1)
        row["connection"] = connection
        row["base_kv"] = _phase_aware_base_kv(_ln_base_kv(a.Bus1), num_phases, connection)
        row["status"] = "Connected" if a.Enabled else "Disconnected"
        row["kw_rating"] = float(a.kW)
        row["kvar_rating"] = float(a.kvar)
        # Not a.kVA directly — a Load specified via kW/pf (rather than
        # kVA/pf) leaves OpenDSS's own kVA property at its unrelated
        # default/leftover value (observed directly: a load allocated up
        # from a tiny nominal kW by Status=variable + AllocationFactors.dss
        # still reported kVA as that original pre-allocation nominal kW,
        # not the real solved kW/kvar) rather than recomputing it, unlike
        # kW/kvar themselves which the solve always keeps current. Deriving
        # it here instead is always correct regardless of which of
        # kW/kvar/kVA the load was originally specified with — kVA =
        # sqrt(kW^2 + kvar^2) is exact whenever kW/kvar are themselves the
        # authoritative rating pair, no different from OpenDSS's own value
        # whenever that happens to already be in sync.
        row["kva_rating"] = _r2((row["kw_rating"] ** 2 + row["kvar_rating"] ** 2) ** 0.5)
        rows.append(row)

    for a in pf_engine.PVSystem:
        row = _inventory_row(a.Name, "PVSystem", _bus_name(a.Bus1), None, circuit_by_bus)
        # The writer never sets PVSystem.Conn, so it always reads back as
        # OpenDSS's "wye" default regardless of actual topology — trace the
        # real connection from upstream instead of trusting it.
        connection = _traced_connection(a.Bus1)
        row["Phasing"] = _phasing(a.Bus1)
        row["connection"] = connection
        row["base_kv"] = _phase_aware_base_kv(_ln_base_kv(a.Bus1), int(a.Phases), connection)
        row["status"] = "Connected" if a.Enabled else "Disconnected"
        row["kw_rating"] = float(a.Pmpp)
        row["kva_rating"] = _r2(a.kVA)
        rows.append(row)

    for a in pf_engine.Storage:
        row = _inventory_row(a.Name, "Storage", _bus_name(a.Bus1), None, circuit_by_bus)
        # Same reasoning as PVSystem above — the writer never sets Conn.
        connection = _traced_connection(a.Bus1)
        row["Phasing"] = _phasing(a.Bus1)
        row["connection"] = connection
        row["base_kv"] = _phase_aware_base_kv(_ln_base_kv(a.Bus1), int(a.Phases), connection)
        row["status"] = "Connected" if a.Enabled else "Disconnected"
        row["kw_rating"] = float(a.kWRated)
        row["kva_rating"] = _r2(a.kVA)
        rows.append(row)

    for a in pf_engine.Vsource:
        if a.Name.lower() == "source" and not a.Enabled:
            # The disabled placeholder Vsource.source that `New Circuit`
            # itself implicitly creates for whichever source gets promoted
            # (see writers/opendss/write.py's _format_vsource_string) — not
            # a real asset, so it shouldn't show up as a phantom
            # "Disconnected" Source row alongside the real, enabled,
            # properly-named source this app re-declares at the same bus.
            # A genuinely disabled real source (any other name) still shows
            # up below, same as a disabled PVSystem/Storage above.
            continue
        row = _inventory_row(a.Name, "Source", _bus_name(a.Bus1), None, circuit_by_bus)
        row["Phasing"] = _phasing(a.Bus1)
        row["status"] = "Connected" if a.Enabled else "Disconnected"
        row["connection"] = "wye"
        row["base_kv"] = _r2(a.BasekV)
        rows.append(row)

    return rows


def _build_power_row(
    a,
    converged: bool,
    regulator_transformer_names: set[str],
    line_device_types: dict[str, str],
    circuit_by_bus: dict[str, str],
) -> dict:
    """One row of solved p/q/current values for any circuit element with a
    Powers()/Currents() reading — every PDElement (Line/Transformer/
    Capacitor/Reactor) as well as Load/PVSystem/Storage/Vsource, so
    powerflow_results.csv covers every energized asset, not just the
    power-delivery ones. Load/PVSystem/Storage/Vsource have only Bus1 (no
    Bus2) and no NormAmps rating - both are handled generically (a missing
    Bus2 already falls out of the existing hasattr checks; NormAmps is
    read via getattr, None when absent) rather than needing a separate
    code path per element type.

    circuit_id is the Name of the Vsource energizing this element's from_bus
    (see _trace_circuit_ids) — None if from_bus isn't reachable from any
    enabled Vsource.
    """
    if hasattr(a, "Buses"):
        buses = list(a.Buses)
    else:
        buses = [a.Bus1] + ([a.Bus2] if hasattr(a, "Bus2") else [])
    bus_parts_list = [b.split(".") for b in buses]
    bus1_parts = bus_parts_list[0]
    bus2_parts = bus_parts_list[1] if len(bus_parts_list) > 1 else [None]

    p_all = a.Powers().real
    q_all = a.Powers().imag
    currents = a.Currents()
    i_mag_all = np.abs(currents)
    i_ang_all = np.degrees(np.angle(currents))
    phase_indices = _phase_conductor_indices(a.NodeOrder())

    idx = [phase_indices.get(phase) for phase in (1, 2, 3)]
    p = [p_all[i] if i is not None else None for i in idx]
    q = [q_all[i] if i is not None else None for i in idx]
    kva = [None if p[n] is None else float(np.hypot(p[n], q[n])) for n in range(3)]
    i_mag = [i_mag_all[i] if i is not None else None for i in idx]
    i_ang = [i_ang_all[i] if i is not None else None for i in idx]

    asset_type = a._cls_name
    if asset_type == "Transformer" and a.Name.lower() in regulator_transformer_names:
        asset_type = "Regulator"
    elif asset_type == "Line":
        asset_type = line_device_types.get(a.Name.lower(), asset_type)
    elif asset_type == "Vsource":
        # Matches asset_inventory.csv's label for the same element — "Source"
        # is the meaningful real-world asset, "Vsource" is just the OpenDSS
        # class name modeling it.
        asset_type = "Source"

    # A transformer/regulator's overload check needs its own basis, separate
    # from every other PDElement's plain max(I) vs NormAmps: i1/i2/i3 above
    # (via _phase_conductor_indices) always read whichever winding is
    # terminal 1 ("Primary" in CYME's own source data, i.e. the HV side —
    # see readers/cyme/equipment/distribution_transformer_three_winding_
    # equipment.py's own winding_number=1 -> PrimaryRatedCapacity mapping),
    # and NormAmps is likewise always computed from that same winding's own
    # kVA/kV (OpenDSS's own default: 1.1 * kVAs[0] / (sqrt(3) * kVs[0])) —
    # so current and rating stay on the same side of a 2-winding unit. But a
    # genuine 3-winding transformer (e.g. delta HV feeding two separate wye
    # secondaries) can have its terminal-1/HV current legitimately exceed
    # terminal 1's own NormAmps if the *combined* load on both secondaries
    # is more than what that single HV winding's own nameplate kVA implies
    # is normal for it alone — a real reading, but not what "this
    # transformer is overloaded" should mean, and not fixable by picking a
    # "more correct" side to read current from (every side's current is
    # only ever a fraction of the total real+reactive power actually moving
    # through the unit). Comparing *total* solved kVA (vector sum of real
    # and reactive power across all 3 phases — not simply kva1+kva2+kva3,
    # which are each already-combined per-phase magnitudes) against the
    # nameplate kVA of a single reference winding (kVAs[0], i.e. the same
    # winding NormAmps/asset_inventory.csv's own kva_rating column already
    # use) sidesteps the whole "which side's current" question entirely —
    # apparent power is (ideally) the same figure regardless of which
    # winding you total it from, so there's no side-mismatch left to have.
    kva_rating_total = None
    kva_total = None
    if asset_type in ("Transformer", "Regulator"):
        xfmr_kvas = list(getattr(a, "kVAs", []))
        if xfmr_kvas:
            kva_rating_total = float(xfmr_kvas[0])
        p_present = [x for x in p if x is not None]
        q_present = [x for x in q if x is not None]
        if p_present:
            kva_total = float(np.hypot(sum(p_present), sum(q_present)))

    return {
        "converged": converged,
        "circuit_id": circuit_by_bus.get(bus1_parts[0].lower()),
        "asset_id": a.Name,
        "asset_type": asset_type,
        "from_bus": bus1_parts[0],
        "to_bus": bus2_parts[0] if len(bus_parts_list) > 1 else None,
        "p1": p[0],
        "p2": p[1],
        "p3": p[2],
        "q1": q[0],
        "q2": q[1],
        "q3": q[2],
        "kva1": kva[0],
        "kva2": kva[1],
        "kva3": kva[2],
        "i1": i_mag[0],
        "i2": i_mag[1],
        "i3": i_mag[2],
        "i1_angle": i_ang[0],
        "i2_angle": i_ang[1],
        "i3_angle": i_ang[2],
        "max_rating_amps": getattr(a, "NormAmps", None),
        # Transformer/Regulator-only overload basis — see the comment above
        # kva_rating_total's own assignment for why. None for every other
        # asset_type (Line/Switch/Capacitor/.../Source), which stick with
        # the plain max(I) vs max_rating_amps check above instead.
        "kva_total": kva_total,
        "kva_rating_total": kva_rating_total,
    }


def _is_split_phase_pair(angle_x: float, angle_y: float) -> bool:
    """True when this pair's own solved angles sit closer to 180 degrees
    apart than 120 — a center-tapped single-phase secondary (a "1-phase,
    3-wire" 120/240V service off a single distribution transformer, or a
    single-phase-to-2-phase-delta transformer's 2-wire secondary — common on
    North American residential circuits) has its two "phases" 180 degrees
    apart, since they're really the two ends of one winding, not two legs of
    a three-phase source, unlike a normal three-phase pair (any two of A/B/C,
    120 degrees apart).

    Classified from this pair's own solved angles rather than a fixed
    per-bus assumption — a real circuit mixes both connection types, and
    phase *count*/labeling alone can't tell them apart (a split-phase
    secondary's two legs are still numbered 1/2 same as any other pair).
    Snapping to whichever of 120/180 degrees the actual angle separation is
    closer to (rather than solving the exact sqrt(3)-generalizing
    2*sin(diff/2) formula from the live angle directly) keeps the base a
    fixed per-unit reference point that doesn't itself drift with the
    solve's own real angle imbalance.
    """
    diff = abs((angle_x - angle_y + 180) % 360 - 180)  # shortest way around, 0-180
    return abs(diff - 180) < abs(diff - 120)


def _ll_base_factor(angle_x: float, angle_y: float) -> float:
    """The ratio between a line-to-line pair's own voltage base and the
    line-to-neutral base it's built from (see _trace_base_kv) — sqrt(3) for
    a normal three-phase pair, 2 for a split-phase one (see
    _is_split_phase_pair). VbaseLL there is 2xVbase_LN, not sqrt(3)xVbase_LN
    — a flat sqrt(3) for every pair regardless of this overstates that
    pair's own base by ~16%, understating its true per-unit reading by the
    same fraction on every split-phase secondary bus in the model.
    """
    return 2.0 if _is_split_phase_pair(angle_x, angle_y) else SQRT3


def _bus_solved_phase_angles(pf_engine: Any, bus_name: str) -> Optional[list[float]]:
    """This bus's own solved voltage angles (degrees), one per real phase
    (1/2/3 — a bare neutral conductor, if the bus has one, is excluded same
    as _build_voltage_row's own ``phasors`` dict) — used by _winding_ln_kv
    to tell a genuine two-of-three-phase wye tap (120 degrees apart, needs
    the normal sqrt(3) line-to-neutral base) apart from a split-phase 2-wire
    secondary (180 degrees apart, needs /2 instead — see
    _is_split_phase_pair). None if the bus doesn't exist in the solved
    engine at all (shouldn't normally happen — this is only ever called
    with a bus name the Transformer object itself just declared).
    """
    try:
        bus = pf_engine.Bus[bus_name]
    except Exception:
        return None
    nodes = list(bus.Nodes)
    v_angle = bus.VMagAngle[1::2]  # angles at odd indices, same convention as _build_voltage_row
    return [v_angle[nodes.index(phase)] for phase in nodes if phase in (1, 2, 3)]


def _winding_ln_kv(
    conn: str, kv: float, xfmr_phases: int, secondary_angles: Optional[list[float]] = None
) -> float:
    """A transformer winding's own declared rated kV (Transformer.kVs[i]),
    converted to the true line-to-neutral-equivalent reference
    _build_voltage_row's formulas need — see _trace_base_kv.

    A wye winding's declared kV is line-to-line, needing /sqrt(3); so is a
    delta winding's (always line-to-line regardless of the transformer's
    own phase count — even a single-phase unit tapped phase-to-phase off a
    multi-phase backbone is still rated at that backbone's own line-to-line
    class, not a per-winding one) — *unless*:

    - the transformer itself is single-phase (``xfmr_phases == 1``) *and*
      this winding is wye, where OpenDSS's own documented Transformer
      convention is that kV is already the winding's own direct terminal
      (line-to-neutral) voltage — there's no separate line-to-line reading
      for a lone conductor to begin with, so dividing by sqrt(3) again is
      exactly the mistake _trace_base_kv replaces.
    - this specific winding's own secondary bus solves with exactly two
      real phases 180 degrees apart rather than 120 — a split-phase 2-wire
      secondary (the two ends of one center-tapped winding, not two legs of
      a three-phase source — same case _is_split_phase_pair/_ll_base_factor
      already handle for the *pu* side of a line-to-line reading). Neither
      the wye/delta tag nor the transformer's own overall phase count
      reliably says which of the two this is — a 2-conductor, no-neutral
      winding can be either a genuine phase-to-phase tap (120 degrees) or a
      split-phase secondary (180), on a wye *or* delta tag, on a single- or
      multi-phase transformer object — so only the winding's own *solved*
      angles can tell them apart. Confirmed directly against a real
      single-phase (Phases=1), 2-winding transformer (wdg=1
      wye bus.2 kv=7.2 — the primary, unaffected; wdg=2 *delta* bus.2.3
      kv=4.8 — the secondary): despite its "delta" tag, its two secondary
      conductors solve 180 degrees apart (a genuine split-phase secondary,
      confirmed by direct simulation of the same shape) — the old
      conn=="delta"-always-sqrt(3) rule landed on 4.8/sqrt(3) = 2.77kV
      instead of the correct 4.8/2 = 2.4kV, understating every per-unit
      voltage reading on that bus by the same ~16% _ll_base_factor's own
      docstring describes for the line-to-line case.
    """
    if xfmr_phases == 1 and (conn or "").strip().lower() != "delta":
        return kv
    if secondary_angles is not None and len(secondary_angles) == 2 and _is_split_phase_pair(
        secondary_angles[0], secondary_angles[1]
    ):
        return kv / 2.0
    return kv / SQRT3


def _trace_base_kv(pf_engine: Any, reg_xfmr_names: set[str]) -> dict[str, float]:
    """Maps each bus (lowercased) to its true line-to-neutral-equivalent
    voltage base, in kV — traced downstream from each enabled Vsource
    through the backbone Line/Transformer/Capacitor/Reactor network, the
    same walk _trace_connections uses for wye/delta connection type (see
    that function's own docstring for why Capacitor/Reactor edges are
    included too — a regulator modeled autotransformer-style commonly
    bridges its two sides with a series reactor per phase, not a second
    Transformer winding).

    Deliberately never reads pf_engine.Bus.kVBase (OpenDSS's own computed
    base) at all. That value comes from OpenDSS's own CalcVoltageBases (or
    an explicit SetkVBase) and, at least for a single-phase transformer's
    own wye secondary winding, is not reliably the true line-to-neutral
    reference: verified directly against a real circuit (SFO test feeder)
    where a Transformer.Phases=1, 3-winding, wye/wye secondary rated at a
    declared 0.12 kV reported Bus.kVBase as 0.12 correctly on its own, but
    a separate correction this function replaces (which assumed
    Bus.kVBase is *always* declared-line-to-line/sqrt(3), universally true
    for this driver's own writer output but not for this foreign,
    CalcVoltageBases-based model) then silently turned that already-correct
    0.12 into 0.104 — an 8% understatement large enough to flag a normal
    bus as a false overvoltage. Tracing forward from each transformer's own
    declared winding kV (see _winding_ln_kv) instead of trying to reverse-
    engineer whatever OpenDSS itself already did to Bus.kVBase sidesteps
    that whole class of mistake — the winding's own rated kV, and whether
    it's wye or delta and how many phases the transformer itself has, are
    unambiguous, authored facts, not something to infer from either
    Bus.kVBase or the solve's own angles.

    Only a genuine Transformer winding changes the base — every other
    element (lines, switches, fuses, reclosers, capacitors/reactors) passes
    the upstream base through unchanged. A *regulator* transformer (present
    in ``reg_xfmr_names``) only passes the base through unchanged too, but
    — unlike _trace_connections, which excludes every regulator uniformly
    — only when it's the single-phase, one-Transformer-object-per-phase
    shape this driver's own CYME writer (and most others) use for a
    fine-tuning LTC bank: there, the "secondary" winding's own declared kV
    is a small series-boost rating from the autotransformer expansion (see
    writers/opendss/write.py's _expand_delta_regulator_autotransformer),
    not the bus's real voltage, so it must be skipped. A regulator whose
    own Transformer instead carries every available phase in and out on
    both windings (``Phases >= 2`` — a genuine multi-phase transformer that
    also happens to have RegControl/LTC tap control, e.g. a substation
    transformer modeled directly with mintap/maxtap and a RegControl,
    never expanded into per-phase autotransformer units) has real,
    trustworthy declared kV values — verified directly against a real
    substation transformer (230kV delta primary / 34.5kV wye secondary,
    Phases=3, with a RegControl on winding 2) that, before this
    distinction, had its true 34.5kV secondary base silently skipped in
    favor of the source's own 230kV, reporting a bus reading ~0.16 pu
    instead of the correct ~1.04 pu. Every winding of a multi-winding
    transformer is traced independently (not just the first), so a genuine
    3-winding unit whose secondary and tertiary land on two different
    buses gets each of their own correct, independent bases rather than
    only the first.
    """
    downstream: dict[str, list[tuple[str, Optional[float]]]] = {}
    for a in pf_engine.PDElement:
        cls_name = a._cls_name
        if cls_name == "Line":
            buses = list(a.Buses) if hasattr(a, "Buses") else [a.Bus1] + (
                [a.Bus2] if hasattr(a, "Bus2") else []
            )
            if len(buses) < 2:
                continue
            b1 = _bus_name(buses[0]).lower()
            b2 = _bus_name(buses[1]).lower()
            downstream.setdefault(b1, []).append((b2, None))
            downstream.setdefault(b2, []).append((b1, None))
        elif cls_name == "Transformer":
            buses = list(a.Buses)
            if len(buses) < 2:
                continue
            primary_bus = _bus_name(buses[0]).lower()
            xfmr_phases = int(a.Phases)
            # Only the single-phase autotransformer-style regulator shape
            # has unreliable declared kV — see this function's own
            # docstring. A regulator whose transformer carries every
            # available phase (>= 2) is treated as a normal, base-changing
            # winding boundary regardless of the RegControl tag.
            skip_as_regulator = a.Name.lower() in reg_xfmr_names and xfmr_phases < 2
            conns = list(a.Conns_str)
            kvs = list(a.kVs)
            for i in range(1, len(buses)):
                secondary_bus = _bus_name(buses[i]).lower()
                new_base = None
                if not skip_as_regulator and i < len(conns) and i < len(kvs):
                    secondary_angles = _bus_solved_phase_angles(pf_engine, secondary_bus)
                    new_base = _winding_ln_kv(conns[i], float(kvs[i]), xfmr_phases, secondary_angles)
                downstream.setdefault(primary_bus, []).append((secondary_bus, new_base))

    for dss_class in (pf_engine.Capacitor, pf_engine.Reactor):
        for a in dss_class:
            b2_spec = getattr(a, "Bus2", None)
            if not a.Bus1 or not b2_spec:
                continue
            b1 = _bus_name(a.Bus1).lower()
            b2 = _bus_name(b2_spec).lower()
            if b1 == b2:
                continue
            downstream.setdefault(b1, []).append((b2, None))
            downstream.setdefault(b2, []).append((b1, None))

    base_kv_by_bus: dict[str, float] = {}
    queue: deque[str] = deque()
    for src in pf_engine.Vsource:
        if not src.Enabled:
            continue
        src_bus = _bus_name(src.Bus1).lower()
        if src_bus in base_kv_by_bus:
            continue
        src_phases = int(getattr(src, "Phases", 3))
        base_kv_by_bus[src_bus] = float(src.BasekV) / SQRT3 if src_phases >= 2 else float(src.BasekV)
        queue.append(src_bus)

    while queue:
        bus = queue.popleft()
        current = base_kv_by_bus[bus]
        for neighbor, new_base in downstream.get(bus, []):
            if neighbor in base_kv_by_bus:
                continue
            base_kv_by_bus[neighbor] = new_base if new_base is not None else current
            queue.append(neighbor)

    return base_kv_by_bus


def _build_voltage_row(
    a, converged: bool, circuit_by_bus: dict[str, str], connection: str, base_kv: float
) -> dict:
    """``connection`` is this bus's own wye/delta connection type (see
    _trace_connections) — it decides which of the line-to-neutral or
    line-to-line readings vmin_pu/vmax_pu (the violation-check columns) are
    built from: a delta bus has no real neutral reference, so its only
    physically meaningful voltage is line-to-line; a wye bus's is
    line-to-neutral. There is no third option to fall back to when neither
    is available at a given bus — vmin_pu/vmax_pu are simply None there.

    Previously this picked whichever of the two candidates came closer to
    1.0 pu, without knowing the bus's real connection — a guess that could
    (and, on a real circuit, did) silently pick the wrong one. That failure
    is sharpest on a 2-conductor delta bus (the common shape for a
    single-phase tap off a delta system, e.g. phases A/C only, no B): only
    one of the three line-to-line pairs is even computable there, so the
    *other* occupied phase had no line-to-line candidate to fall back to at
    all, and silently used a phase-to-"neutral" reading instead — physically
    meaningless for an ungrounded conductor with no neutral.

    ``base_kv`` is this bus's own line-to-neutral-equivalent voltage base,
    in kV — the caller's already-traced result from _trace_base_kv, not
    ``a.kVBase`` (OpenDSS's own computed value, unreliable for a
    single-phase transformer's own wye secondary winding — see
    _trace_base_kv's own docstring for why).
    """
    phases = list(a.Nodes)
    v_abs = a.VMagAngle[::2]  # magnitudes (even indices)
    v_angle = a.VMagAngle[1::2]  # angles (odd indices)
    phasors = {
        phase: v_abs[phases.index(phase)] * np.exp(1j * np.radians(v_angle[phases.index(phase)]))
        for phase in phases
        if phase in (1, 2, 3)  # exclude non-phase conductors (e.g. an explicit neutral node)
    }
    vll = {
        (x, y): abs(phasors[x] - phasors[y])
        for x, y in LL_PHASE_PAIRS
        if x in phasors and y in phasors
    }

    ln_base = base_kv * 1000.0
    if connection == "delta":
        # Every line-to-line pair actually present at this bus, not a fixed
        # per-phase (X, X+1) assumption — a 2-conductor delta bus only ever
        # has one of the three pairs at all, and both of its phases
        # describe that one same reading, not two independent ones.
        slot_pu = [
            vll[pair]
            / (
                ln_base
                * _ll_base_factor(v_angle[phases.index(pair[0])], v_angle[phases.index(pair[1])])
            )
            for pair in LL_PHASE_PAIRS
            if pair in vll
        ]
    else:
        slot_pu = [abs(phasors[phase]) / ln_base for phase in (1, 2, 3) if phase in phasors]

    vmin_pu = min(slot_pu) if slot_pu else None
    vmax_pu = max(slot_pu) if slot_pu else None
    return {
        "converged": converged,
        "circuit_id": circuit_by_bus.get(a.Name.lower()),
        "Bus": a.Name,
        # The caller's traced base_kv (see _trace_base_kv), not a.kVBase raw,
        # so per-unit math done downstream from this base_kv column lands on
        # the same true line-to-neutral-equivalent reference this row's own
        # vmin_pu/vmax_pu were computed from.
        "base_kv": base_kv,
        "vph1_abs": v_abs[phases.index(1)] if 1 in phases else None,
        "vph2_abs": v_abs[phases.index(2)] if 2 in phases else None,
        "vph3_abs": v_abs[phases.index(3)] if 3 in phases else None,
        "vph1_angle": v_angle[phases.index(1)] if 1 in phases else None,
        "vph2_angle": v_angle[phases.index(2)] if 2 in phases else None,
        "vph3_angle": v_angle[phases.index(3)] if 3 in phases else None,
        "vll12_abs": vll.get((1, 2)),
        "vll23_abs": vll.get((2, 3)),
        "vll31_abs": vll.get((3, 1)),
        "vmin_pu": vmin_pu,
        "vmax_pu": vmax_pu,
    }


class SolveResult(NamedTuple):
    """Result of solve_master(): the solved engine (or None if the solve
    could not even be attempted/failed), whether it converged, and — for the
    SOLVER log section and the "process should not fail, surface the altdss
    error" requirement — the exact DSS command attempted and the altdss error
    message, if any.
    """

    engine: Any
    converged: bool
    command: Optional[str]
    error: Optional[str]


def solve_master(output_path: Path, load_mult: float = 1.0) -> SolveResult:
    """
    Solve output_path/Master.dss exactly once. Never raises: a missing
    Master.dss or an altdss compile/solve failure both come back as
    SolveResult(engine=None, converged=False, ...) with the attempted command
    and the altdss error message captured for the SOLVER log section, so a
    solver crash always surfaces as a message to the user rather than an
    unhandled exception.

    ``load_mult`` scales every load in the circuit uniformly (OpenDSS's own
    circuit-wide ``Set LoadMult=`` value — see redirect_and_solve) — so a user can quickly re-solve the same
    circuit at, say, 1.5x its rated load without editing the model itself.
    Defaults to 1.0 (no scaling) for every caller that doesn't pass one.
    """
    master_path = output_path / "Master.dss"
    if not master_path.exists():
        logger.warning(f"  [SOLVER] Power flow skipped — {master_path.name} not found")
        return SolveResult(engine=None, converged=False, command=None, error=None)

    command = (
        f'Redirect "{master_path}"; Set LoadMult={load_mult}; '
        f"Set MaxIterations={SOLVER_MAX_ITERATIONS}; Set MaxControlIter={SOLVER_MAX_CONTROL_ITER}"
    )
    logger.info("  [SOLVER] Running power flow …")
    logger.info(f"  [SOLVER] Command: {command}")

    try:
        pf_engine = redirect_and_solve(master_path, load_mult=load_mult)
    except Exception as exc:
        error_message = str(exc)
        logger.error(f"  [SOLVER] Power flow failed — command: {command}")
        # logger.exception (not .error) so the full traceback lands in
        # CloudWatch alongside the message — str(exc) alone is the whole
        # story for a clean altdss DSSException (error number + message +
        # file/line), but for anything else (a non-DSS exception from
        # deeper in the native engine) the traceback is often the only way
        # to tell what actually went wrong.
        logger.exception(f"  [SOLVER] altdss error: {error_message}")
        return SolveResult(engine=None, converged=False, command=command, error=error_message)

    converged = bool(pf_engine.Solution.Converged)
    logger.info(f"  [SOLVER] Power flow {'converged' if converged else 'DID NOT CONVERGE'}")
    return SolveResult(engine=pf_engine, converged=converged, command=command, error=None)


def _voltage_extremes(voltage_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """grid_vpu_min/_node and grid_vpu_max/_node across a set of
    voltage_results.csv rows — factored out of build_powerflow_summary_rows
    so it can be applied once per circuit's own subset of voltage_rows.
    """
    valid_min = [
        (r["vmin_pu"], r["Bus"])
        for r in voltage_rows
        if r["vmin_pu"] is not None and r["vmin_pu"] >= 0.1
    ]
    valid_max = [(r["vmax_pu"], r["Bus"]) for r in voltage_rows if r["vmax_pu"] is not None]
    vmin, vmin_bus = min(valid_min, key=lambda t: t[0]) if valid_min else (None, None)
    vmax, vmax_bus = max(valid_max, key=lambda t: t[0]) if valid_max else (None, None)
    return {
        "grid_vpu_min": vmin,
        "grid_vpu_min_node": vmin_bus,
        "grid_vpu_max": vmax,
        "grid_vpu_max_node": vmax_bus,
    }


def build_powerflow_summary_rows(
    pf_engine: Any,
    converged: bool,
    voltage_rows: list[dict[str, Any]],
    graph_result: dict[str, list],
) -> list[dict[str, Any]]:
    """
    Build the per-circuit grid summary written to powerflow_summary.csv: one
    row per enabled Vsource (see _trace_circuit_ids — each Vsource models one
    real circuit/feeder head, e.g. a multi-feeder DSS model with several
    `New VSource.<name> ...` entries), each scoped to just that circuit's own
    buses/elements — convergence, min/max per-unit voltage + owning bus,
    total active/reactive losses, total active/reactive power by phase, and
    asset-type counts.

    loop_count/isolated_node_count/isolated_tie_fed_node_count are the one
    exception: whole-grid topology counts repeated identically on every row,
    not split per circuit — a loop can tie two circuits together, and an
    isolated bus was never reached by any circuit's trace in the first
    place, so neither is reliably attributable to a single circuit.

    ``voltage_rows`` are the same rows build_powerflow_summary() writes to
    voltage_results.csv (each already carries vmin_pu/vmax_pu and
    circuit_id, from that same call's own _trace_circuit_ids). pf_engine may
    be None if the solve failed, in which case a single row is returned —
    circuit_id None, every numeric field besides ``power_flow_converged``
    None, and ``voltage_rows`` used unfiltered (there is no engine to
    resolve real circuit ids from). Same single null row, for the same
    reason, if pf_engine exists but has no enabled Vsource at all (nothing
    energizes anything, so there is no real circuit to report on) — rather
    than a misleading circuit_id=None row that would otherwise mix
    zero-everywhere bus_count (nothing is in circuit_by_bus) with
    whole-grid line/asset counts (every element's own circuit resolves to
    the same None, so a naive per-circuit-id filter would just match all of
    them).
    """
    topology_counts = {
        "loop_count": len(graph_result.get("loops", [])),
        "isolated_node_count": len(graph_result.get("isolated", [])),
        "isolated_tie_fed_node_count": len(graph_result.get("isolated_tie_fed", [])),
    }

    def _null_row() -> list[dict[str, Any]]:
        row: dict[str, Any] = {
            "circuit_id": None,
            "power_flow_converged": converged,
            **_voltage_extremes(voltage_rows),
            "total_active_loss_kw": None,
            "total_reactive_loss_kvar": None,
        }
        for n in (1, 2, 3):
            row[f"grid_total_active_power_p{n}"] = None
            row[f"grid_total_reactive_power_q{n}"] = None
        for cls_name in ("Bus", "Line", "Switch", *_ASSET_COUNT_CLASSES):
            row[f"{cls_name.lower()}_count"] = None
        row.update(topology_counts)
        return [{k: _json_safe(v) for k, v in row.items()}]

    if pf_engine is None:
        return _null_row()

    circuit_by_bus = _trace_circuit_ids(pf_engine)
    circuit_ids = [src.Name for src in pf_engine.Vsource if src.Enabled]
    if not circuit_ids:
        return _null_row()

    pd_element_bus1 = {
        a.Name.lower(): (list(a.Buses)[0] if hasattr(a, "Buses") else a.Bus1)
        for a in pf_engine.PDElement
    }
    switch_names = {s.Name for s in pf_engine.Line.batch(Switch=True)}

    # With only one real circuit in the whole model (by far the common
    # case), there is no ambiguity for a per-element aggregate to resolve —
    # every enabled element/asset unavoidably belongs to it, full stop. Line/
    # asset-class counts and total losses below count directly off the
    # engine in that case (e.g. len(list(pf_engine.Load)) for load_count)
    # rather than through _element_circuit_id's bus-reachability trace, so a
    # gap in that trace can never again silently zero out (or undercount) a
    # count/total that has only one possible right answer regardless — the
    # same failure mode _trace_circuit_ids's bidirectional-adjacency fix
    # already closed for one specific case, but a raw count sidesteps the
    # whole class of bug for single-circuit models rather than depending on
    # the trace being exhaustively bug-free. bus_count is deliberately NOT
    # included in this bypass: an isolated island (if one exists) still
    # shouldn't count as part of the one circuit's own buses, matching
    # isolated_node_count's existing "not attributable to a circuit"
    # treatment — see the class docstring above. A genuine multi-circuit
    # model (len(circuit_ids) > 1) still needs the real per-element trace,
    # since there the "which circuit" question has more than one possible
    # answer.
    single_circuit = len(circuit_ids) == 1

    rows: list[dict[str, Any]] = []
    for circuit_id in circuit_ids:
        circuit_voltage_rows = [r for r in voltage_rows if r.get("circuit_id") == circuit_id]
        row = {
            "circuit_id": circuit_id,
            "power_flow_converged": converged,
            **_voltage_extremes(circuit_voltage_rows),
        }

        # AltDSS PDElement.Losses() is in VA (watts/vars); divide by 1000 to
        # match the kW/kvar units used everywhere else in this module. Only
        # an enabled element was actually part of the solved Y-matrix — see
        # power_elements's identical Enabled guard in build_powerflow_summary.
        active_loss = reactive_loss = 0.0
        for a in pf_engine.PDElement:
            if not a.Enabled:
                continue
            if single_circuit or _element_circuit_id(a, circuit_by_bus, pd_element_bus1) == circuit_id:
                losses = a.Losses()
                active_loss += losses.real
                reactive_loss += losses.imag
        row["total_active_loss_kw"] = active_loss / 1000.0
        row["total_reactive_loss_kvar"] = reactive_loss / 1000.0

        p_totals = [0.0, 0.0, 0.0]
        q_totals = [0.0, 0.0, 0.0]
        for src in pf_engine.Vsource:
            if not src.Enabled or src.Name != circuit_id:
                continue
            p_all = src.Powers().real
            q_all = src.Powers().imag
            phase_indices = _phase_conductor_indices(src.NodeOrder())
            for n, phase in enumerate((1, 2, 3)):
                idx = phase_indices.get(phase)
                if idx is not None:
                    p_totals[n] += p_all[idx]
                    q_totals[n] += q_all[idx]
        for n in (1, 2, 3):
            row[f"grid_total_active_power_p{n}"] = p_totals[n - 1]
            row[f"grid_total_reactive_power_q{n}"] = q_totals[n - 1]

        # Switches are Lines with Switch=True in OpenDSS, not a separate
        # class — split out of the plain Line count the same way
        # graph_validator.build_grid_graph_from_dss does.
        row["bus_count"] = sum(1 for c in circuit_by_bus.values() if c == circuit_id)
        line_count = switch_count = 0
        for a in pf_engine.Line:
            if not single_circuit and _element_circuit_id(a, circuit_by_bus, pd_element_bus1) != circuit_id:
                continue
            if a.Name in switch_names:
                switch_count += 1
            else:
                line_count += 1
        row["line_count"] = line_count
        row["switch_count"] = switch_count

        for cls_name in _ASSET_COUNT_CLASSES:
            cls = getattr(pf_engine, cls_name)
            if single_circuit:
                row[f"{cls_name.lower()}_count"] = len(list(cls))
            else:
                row[f"{cls_name.lower()}_count"] = sum(
                    1
                    for a in cls
                    if _element_circuit_id(a, circuit_by_bus, pd_element_bus1) == circuit_id
                )

        row.update(topology_counts)
        rows.append({k: _json_safe(v) for k, v in row.items()})

    return rows


def build_powerflow_summary(
    pf_engine: Any, converged: bool, output_path: Path
) -> PowerFlowSummary:
    """
    Given an already-solved engine (see solve_master), compute the eight
    per-element result sets a power-flow run reports on: powerflow_results,
    voltage_results, asset_inventory, load_summary, gen_summary,
    load_mismatch, gen_mismatch, zero_kw_loads. asset_inventory carries
    nameplate/static properties (phasing, connection, ratings, status,
    voltage settings) — powerflow_results carries the solved p/q/current
    values instead, for every energized asset (Line/Switch/Fuse/Recloser/
    Transformer/Regulator/Capacitor/Reactor, Load, PVSystem, Storage, and
    the source itself), not just the power-delivery elements PDElement
    alone would cover.
    load_summary/gen_summary (and their _mismatch counterparts) remain
    Load/PVSystem-only and rated-vs-solved-mismatch-focused — a narrower,
    complementary purpose powerflow_results doesn't replace. zero_kw_loads
    is a data-quality warning, not a solved-vs-rated mismatch: every Load
    whose nameplate ``kW`` is exactly 0 (almost always a modeling mistake —
    an unset/misread rating rather than an intentionally zero-consumption
    load), regardless of whether the power flow otherwise converged cleanly.

    This function itself never writes a file — it only computes and returns
    every row set as a PowerFlowSummary (see there); excel_export.
    write_powerflow_excel_workbooks is what actually writes them out (as
    xlsx sheets, alongside the topology-issue rows and the per-circuit grid
    summary computed elsewhere in the pipeline — see
    pipeline.run_powerflow_pipeline). Splitting compute from write here is
    what lets several row sets computed at different points in the pipeline
    (this function's own eight, plus summary_rows and the topology-issue
    rows) land as sheets in the *same* two-or-three xlsx workbooks without
    each one needing to know about the others' output file.

    Returns PowerFlowSummary(False, [], [], [], [], [], [], [], []) without
    computing anything if pf_engine is None (solve failed/skipped — see
    solve_master).
    """
    if pf_engine is None:
        return PowerFlowSummary(
            converged=False, voltage_rows=[], power_rows=[], inventory_rows=[],
            load_rows=[], pv_rows=[], load_mismatch_rows=[], pv_mismatch_rows=[],
            zero_kw_load_rows=[],
        )

    load_rows = []
    for a in pf_engine.Load:
        bus_parts = a.Bus1.split(".")
        bus = bus_parts[0]
        phases = bus_parts[1:]
        p = a.Powers().real.sum()
        q = a.Powers().imag.sum()
        load_rows.append(
            {
                "converged": converged,
                "Load": a.Name,
                "Bus": bus,
                "1": 1 if "1" in phases else 0,
                "2": 1 if "2" in phases else 0,
                "3": 1 if "3" in phases else 0,
                "kW": a.kW,
                "kvar": a.kvar,
                "P": p,
                "Q": q,
            }
        )

    circuit_by_bus = _trace_circuit_ids(pf_engine)
    reg_xfmr_names = regulator_transformer_names(pf_engine)
    connection_by_bus = _trace_connections(pf_engine, reg_xfmr_names)
    base_kv_by_bus = _trace_base_kv(pf_engine, reg_xfmr_names)
    voltage_rows = [
        _build_voltage_row(
            a,
            converged,
            circuit_by_bus,
            connection_by_bus.get(a.Name.lower(), "wye"),
            base_kv_by_bus.get(a.Name.lower(), a.kVBase),
        )
        for a in pf_engine.Bus
    ]

    pv_rows = []
    for a in pf_engine.PVSystem:
        bus_parts = a.Bus1.split(".")
        bus = bus_parts[0]
        phases = bus_parts[1:]
        p = a.Powers().real.sum()
        q = a.Powers().imag.sum()
        pv_rows.append(
            {
                "converged": converged,
                "PVSystem": a.Name,
                "Bus": bus,
                "1": 1 if "1" in phases else 0,
                "2": 1 if "2" in phases else 0,
                "3": 1 if "3" in phases else 0,
                "Pmpp": a.Pmpp,
                "kVA": a.kVA,
                "P": p,
                "Q": q,
            }
        )

    line_devices = line_device_types(output_path)
    # PDElement alone leaves out every power-conversion element (Load,
    # PVSystem, Storage) and the source itself - powerflow_results.csv
    # should report solved p/q/current for every energized asset, not just
    # the power-delivery ones. A disabled element was never part of the
    # solve (not in the Y-matrix), so Powers()/Currents() on one isn't just
    # meaningless — OpenDSS can outright crash querying it (observed on a
    # disabled default Vsource.source left over from a `New Circuit` +
    # `Edit VSource.source enabled=N` + a separate real source pattern:
    # "Error 327 ... GetCurrents for Element: source ... Access violation
    # ... Inadequate storage allotted for circuit element").
    power_elements = [
        a
        for a in (
            *pf_engine.PDElement,
            *pf_engine.Load,
            *pf_engine.PVSystem,
            *pf_engine.Storage,
            *pf_engine.Vsource,
        )
        if a.Enabled
    ]
    power_rows = [
        _build_power_row(a, converged, reg_xfmr_names, line_devices, circuit_by_bus)
        for a in power_elements
    ]
    inventory_rows = build_asset_inventory(pf_engine, output_path, reg_xfmr_names, line_devices)

    # Only load_df/pv_df need to survive as real DataFrames past this point —
    # the diff_kW/diff_kvar/diff_P mismatch computation below needs the
    # column arithmetic; voltage/power/inventory never did anything but get
    # written straight to CSV, which excel_export.write_powerflow_excel_workbooks
    # now owns instead (from the plain row lists already computed above).
    load_df = pd.DataFrame(load_rows, columns=_LOAD_COLUMNS)
    pv_df = pd.DataFrame(pv_rows, columns=_PV_COLUMNS)

    if load_df.empty:
        load_mismatch = load_df
        zero_kw_loads = load_df
    else:
        load_df["diff_kW"] = abs(load_df["kW"] - load_df["P"])
        load_df["diff_kvar"] = abs(load_df["kvar"] - load_df["Q"])
        load_mismatch = load_df[
            (load_df["diff_kW"] / load_df["kW"].abs().clip(lower=1e-9) > LOAD_KW_THRESHOLD)
            | (load_df["diff_kvar"] / load_df["kvar"].abs().clip(lower=1e-9) > LOAD_KVAR_THRESHOLD)
        ]
        zero_kw_loads = load_df[load_df["kW"] == 0]

    if pv_df.empty:
        pv_mismatch = pv_df
    else:
        pv_df["diff_P"] = abs(pv_df["Pmpp"] - pv_df["P"].abs())
        pv_mismatch = pv_df[
            pv_df["diff_P"] / pv_df["Pmpp"].abs().clip(lower=1e-9) > PV_PMPP_THRESHOLD
        ]

    logger.info(
        f"  Power flow {'converged' if converged else 'DID NOT CONVERGE'} — "
        f"{len(load_mismatch)} load mismatch(es), {len(pv_mismatch)} PV mismatch(es)"
    )

    return PowerFlowSummary(
        converged=converged,
        voltage_rows=_json_safe_rows(voltage_rows),
        power_rows=_json_safe_rows(power_rows),
        inventory_rows=_json_safe_rows(inventory_rows),
        load_rows=_json_safe_rows(load_df.to_dict(orient="records")),
        pv_rows=_json_safe_rows(pv_df.to_dict(orient="records")),
        load_mismatch_rows=_json_safe_rows(load_mismatch.to_dict(orient="records")),
        pv_mismatch_rows=_json_safe_rows(pv_mismatch.to_dict(orient="records")),
        zero_kw_load_rows=_json_safe_rows(zero_kw_loads.to_dict(orient="records")),
    )


def build_topology_issue_rows(graph_result: dict[str, Any]) -> dict[str, list[dict]]:
    """Turn validate_powerflow()'s graph_result (loops/isolated/
    isolated_tie_fed/phase_issues — see
    validation.graph_validator.validate_topology_dss) into three separate,
    asset-level row sets: loops, isolated_buses, phase_coverage_issues. One
    row per asset involved in a warning (a bus for a loop/isolation issue, a
    Line/Load for a phase-coverage one), not one row per warning message, so
    the rows identify exactly the assets a warning named.

    Pure computation, like build_powerflow_summary — writing these out (as
    xlsx sheets in the "warnings" workbook, alongside load_mismatch/
    gen_mismatch) is excel_export.write_powerflow_excel_workbooks' job, not
    this function's; see PowerFlowSummary's docstring for why that split
    exists.

    Returns the three row lists, JSON-safe (see PowerFlowSummary), keyed
    "loop_rows"/"isolated_rows"/"phase_rows".
    """
    loop_rows = [
        {"loop_id": loop_id, "position": position, "bus": bus}
        for loop_id, loop in enumerate(graph_result.get("loops", []), start=1)
        for position, bus in enumerate(loop)
    ]

    isolated_rows = [
        {"bus": bus, "reason": "Disconnected from source"}
        for bus in graph_result.get("isolated", [])
    ] + [
        {"bus": bus, "reason": "Only reachable through a currently-open switch"}
        for bus in graph_result.get("isolated_tie_fed", [])
    ]

    phase_rows = [
        {
            "asset": issue["asset"],
            "asset_type": issue["asset_type"],
            "bus": issue["bus"],
            "issue_type": issue["issue_type"],
            "phases_problem": ",".join(issue["phases_problem"]),
            "phases_reference": ",".join(issue["phases_reference"]),
            "message": issue["message"],
        }
        for issue in graph_result.get("phase_issues", [])
    ]

    return {
        "loop_rows": _json_safe_rows(loop_rows),
        "isolated_rows": _json_safe_rows(isolated_rows),
        "phase_rows": _json_safe_rows(phase_rows),
    }


def run_powerflow_summary(output_path: Path) -> PowerFlowSummary:
    """
    Convenience wrapper: solve_master() + build_powerflow_summary() in one
    call, for simple/CLI use where the caller doesn't also need
    validate_powerflow() or the powerflow_summary.csv grid-summary row (see
    open_grid_harbor.pipeline.run_powerflow_pipeline for the full
    orchestration that does need those and reuses the same solved engine).
    """
    solved = solve_master(output_path)
    return build_powerflow_summary(solved.engine, solved.converged, output_path)
