"""
Post-conversion validation of OpenDSS output files.

Two top-level entry points, split by what they need to run:

- validate_conversion() - conversion-fidelity checks (2c, 2e, 2f, 2g, 2h, 2i,
  PHASE, VS, COVERAGE below): CYME source + static DSS output only, no solve.
- validate_powerflow() - the opendss-model checks (PF below, plus grid
  topology via graph_validator): takes an already-solved altdss engine (see
  open_grid_harbor.powerflow.solve_master), no CYME source needed, so it
  can run standalone against a previously-converted project.

merge_results() combines one of each into a single ValidationResult with the
same shape as the original single-pass report, for the chained
convert->powerflow flow.

Checks implemented
------------------
2c     Delta / Wye terminal counts on transformer bus notation
2e     Asset naming uses DeviceNumber (not SectionID or EqID_SectionID)
2f     No spurious intermediate buses in Transformers.dss (a generated-looking
       bus name that is neither a CYME node nor connected to anything else)
2g     Fuse / switch / recloser line Units must be ft
2h     Fuse / switch / recloser Phases must cover all downstream-bus phases
2i     Delta-secondary transformer secondary must span all downstream phases
PHASE  Phase-count consistency: D 3-phase/2-phase need 3 phases defined, D 1-phase
       needs 2, Y N-phase needs exactly N. A missing phase recovered by the
       converter from upstream/downstream conductors (logged as a warning during
       conversion) satisfies this check; only genuinely under-specified windings
       are flagged.
VS     Circuit BasekV == SOURCE EQUIVALENT Voltage; pu == OperatingVoltage1/(Voltage/sqrt(3))
PF     altdss power flow: convergence + load / PV mismatch. The mismatch rows
       themselves are computed once, in open_grid_harbor.powerflow.
       build_powerflow_summary (see LOAD_KW_THRESHOLD/LOAD_KVAR_THRESHOLD/
       PV_PMPP_THRESHOLD there), and passed into validate_powerflow() rather
       than re-derived here against a second, separately-hardcoded threshold
       — an earlier version of this file did exactly that (its own 10%
       thresholds vs. powerflow.py's 5%), which could report a different
       mismatch count here than power_flow_results.xlsx/warnings.xlsx showed
       for the exact same solve (confirmed directly: a real IEEE123 test
       case's 6 flagged loads, all within powerflow.py's 5%-10% band, read
       as "0" here purely because this file's own threshold was stricter).
       Also warns (Phase consistency, same message family as PHASE above) about
       every single-phase Line/Fuse/Switch/Recloser on a delta-connected bus,
       caught here rather than at conversion time since it needs the
       compiled/solved model's own connection-type trace (_check_delta_single_
       phase_lines) - see that function's own docstring.
COVERAGE  Every CYME source asset (transformers, regulators, fuses, switches,
       reclosers, capacitors by DeviceNumber; line/cable segments by SectionID)
       must appear in the OpenDSS output. Counts are reported in SUMMARY as
       Source/Modeled/Unmodeled assets; each unmodeled asset is a listed issue.
       Loads are excluded (DeviceNumber fans out into several per-phase
       Loads.dss entries via CUSTOMER LOADS, which can't be reconciled 1:1).

Checks NOT implemented here (require detailed equipment cross-reference):
2b  Phase count vs source equipment record
2d  Voltage regulator single-phase modelling and RegControl placement
2b  Phase count vs source equipment record
2d  Voltage regulator single-phase modelling and RegControl placement
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from loguru import logger


# ─── constants ─────────────────────────────────────────────────────────────

_TERM_TO_PHASE: dict[int, str] = {1: "A", 2: "B", 3: "C"}
_PHASE_TO_TERM: dict[str, int] = {"A": 1, "B": 2, "C": 3}

_SQRT3 = math.sqrt(3)
_BASEKV_TOL = 0.01    # absolute kV tolerance for BasekV comparison
_PU_TOL     = 0.005   # absolute pu tolerance

# Patterns that reveal a spurious intermediate bus in transformer Buses=
_INTERMEDIATE_RE = re.compile(r"(_primary|_\d+_\d+)$", re.IGNORECASE)

# Match key=value pairs that may contain brackets / parens
_KV_RE = re.compile(r"(\w+)=(\[[^\]]*\]|\([^)]*\)|\S+)")

# Regulator phase suffix on DSS names like DEV1004_A
_REG_SUFFIX_RE = re.compile(r"_[ABC]$", re.IGNORECASE)


def resolve_source_file(source_dir: Path, filenames: str | list[str]) -> Path:
    """Resolves the first of `filenames` found inside `source_dir`, tolerant
    of case (e.g. "load.txt" as well as "Load.txt") — real-world CYME
    exports aren't always consistently cased, and unlike local Windows/macOS
    development, a case-sensitive filesystem (e.g. Linux)
    would otherwise fail to find a differently-cased file outright.

    Also accepts more than one candidate filename, for the same file having
    been seen under more than one name across real exports — e.g. a CYME
    export naming the load section file "Loads.txt" (plural) rather than
    "Load.txt". Pass
    ["Load.txt", "Loads.txt"] to accept either.

    Every candidate's exact case is tried first, in order; only if none of
    those exist does a single case-insensitive scan of the directory run,
    matching any candidate. Falls back to the first candidate's exact
    (likely nonexistent) path when nothing matches at all, so the caller's
    own file-not-found error still surfaces with a name from its own list,
    rather than this function raising a different one.
    """
    candidates = [filenames] if isinstance(filenames, str) else filenames

    for name in candidates:
        exact = source_dir / name
        if exact.exists():
            return exact

    targets = {name.lower() for name in candidates}
    for entry in source_dir.iterdir():
        if entry.is_file() and entry.name.lower() in targets:
            return entry

    return source_dir / candidates[0]


# ─── data classes ──────────────────────────────────────────────────────────

@dataclass
class Issue:
    rule: str    # e.g. "2c", "2g", "PF"
    asset: str   # DSS element name
    message: str # human-readable description

    def __str__(self) -> str:
        return f"[{self.rule:4}] {self.asset} — {self.message}"


@dataclass
class PFMismatch:
    kind: str   # "LOAD" or "PV"
    name: str
    bus: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.kind:4}] {self.name} @ {self.bus} — {self.detail}"


@dataclass
class ValidationResult:
    circuit: str = ""
    issues: list[Issue] = field(default_factory=list)
    pf_converged: Optional[bool] = None   # None = not run / skipped
    pf_skipped: bool = False
    pf_mismatches: list[PFMismatch] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    graph_result: dict = field(default_factory=dict)

    @property
    def verdict(self) -> str:
        if self.issues:
            return "FAIL"
        if self.pf_converged is False:
            return "FAIL"
        return "PASS"


# ─── DSS file parsing ──────────────────────────────────────────────────────

def _parse_dss_object(line: str) -> Optional[dict]:
    """Parse 'new Type.Name key=val …' → dict or None."""
    s = line.strip()
    if not s.lower().startswith("new "):
        return None
    tokens = s.split(None, 2)
    if len(tokens) < 2 or "." not in tokens[1]:
        return None
    dot = tokens[1].index(".")
    obj: dict = {"_type": tokens[1][:dot], "_name": tokens[1][dot + 1:]}
    if len(tokens) > 2:
        for m in _KV_RE.finditer(tokens[2]):
            obj[m.group(1).lower()] = m.group(2).strip()
    return obj


def _load_dss(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        obj = _parse_dss_object(line)
        if obj:
            out.append(obj)
    return out


def _parse_bus(bus_str: str) -> tuple[str, list[int]]:
    """'busname.1.3' → ('busname', [1, 3])."""
    parts = bus_str.strip().split(".")
    bus = parts[0]
    terminals = [int(p) for p in parts[1:] if p.isdigit()]
    return bus, terminals


def _parse_buses(buses_str: str) -> list[tuple[str, list[int]]]:
    """Parse 'Buses=(bus1.1.3, bus2.3)' → [(bus, terminals), …]."""
    inner = buses_str.strip().strip("()")
    return [_parse_bus(b.strip()) for b in inner.split(",") if b.strip()]


def _parse_conns(conns_str: str) -> list[str]:
    """Parse 'Conns=(wye, delta)' → ['wye', 'delta']."""
    inner = conns_str.strip().strip("()")
    return [c.strip().lower() for c in inner.split(",") if c.strip()]


# ─── CYME source loading ────────────────────────────────────────────────────

def _load_source(network_file: Path, equipment_file: Path) -> Optional[dict]:
    """
    Load the CYME sections needed for cross-reference checks.

    Returns None if the source files are not readable.
    """
    try:
        from open_grid_harbor.readers.cyme.utils import read_cyme_data
    except ImportError:
        logger.warning("[VAL] Cannot import read_cyme_data — source checks will be skipped")
        return None

    try:
        section_df = read_cyme_data(str(network_file), "SECTION")
        section_id_map: dict[str, dict] = (
            section_df.set_index("SectionID").to_dict(orient="index")
            if not section_df.empty else {}
        )
    except Exception as exc:
        logger.warning(f"[VAL] Could not parse SECTION from {network_file}: {exc}")
        return None

    # Map DeviceNumber → SectionID for protected-device types
    device_to_section: dict[str, str] = {}
    all_device_numbers: set[str] = set()

    # Per-category DeviceNumber sets, keyed the same way as
    # _ASSET_COVERAGE_DEVICE_CATEGORIES, for the asset-coverage check.
    device_numbers_by_category: dict[str, set[str]] = {}

    for category, cyme_sect, file in [
        ("Transformer", "TRANSFORMER SETTING",      network_file),
        ("Regulator",   "REGULATOR SETTING",        network_file),
        ("Fuse",        "FUSE SETTING",              network_file),
        ("Switch",      "SWITCH SETTING",            network_file),
        ("Recloser",    "RECLOSER SETTING",          network_file),
        ("Capacitor",   "SHUNT CAPACITOR SETTING",   network_file),
    ]:
        category_dns: set[str] = set()
        try:
            df = read_cyme_data(str(file), cyme_sect)
            if not df.empty and "DeviceNumber" in df.columns:
                for _, row in df.iterrows():
                    dn  = str(row.get("DeviceNumber", "")).strip()
                    sid = str(row.get("SectionID",    "")).strip()
                    if dn and dn not in ("nan", "None", ""):
                        all_device_numbers.add(dn)
                        category_dns.add(dn)
                        if sid and sid not in ("nan", "None", ""):
                            device_to_section[dn] = sid
        except Exception:
            pass  # section may not exist
        device_numbers_by_category[category] = category_dns

    # Line/cable segments have no DeviceNumber - they're identified by SectionID.
    line_section_ids: set[str] = set()
    for cyme_sect in [
        "UNDERGROUNDLINE SETTING",
        "OVERHEADLINE SETTING",
        "OVERHEAD BYPHASE SETTING",
        "OVERHEADLINEUNBALANCED SETTING",
    ]:
        try:
            df = read_cyme_data(str(network_file), cyme_sect)
            if not df.empty and "SectionID" in df.columns:
                line_section_ids |= {
                    str(sid).strip() for sid in df["SectionID"] if str(sid).strip()
                }
        except Exception:
            pass  # section may not exist

    node_ids: set[str] = set()
    try:
        node_df = read_cyme_data(str(network_file), "NODE")
        if not node_df.empty and "NodeID" in node_df.columns:
            node_ids = {str(node).strip().lower() for node in node_df["NodeID"]}
    except Exception:
        pass  # section may not exist

    return {
        "node_ids":                    node_ids,
        "section_id_map":              section_id_map,
        "device_to_section":           device_to_section,
        "all_device_numbers":          all_device_numbers,
        "device_numbers_by_category":  device_numbers_by_category,
        "line_section_ids":            line_section_ids,
    }


def _downstream_phases(bus_name: str, section_id_map: dict) -> set[str]:
    """Phase chars present in all CYME sections that start at bus_name."""
    phases: set[str] = set()
    for section in section_id_map.values():
        if str(section.get("FromNodeID", "")) == bus_name:
            p_str = str(section.get("Phase", ""))
            for ch in ("A", "B", "C"):
                if ch in p_str:
                    phases.add(ch)
    return phases


# ─── Rule 2c: transformer terminal counts ──────────────────────────────────

def _check_transformer_terminals(
    transformers: list[dict],
    xfmr_codes: dict[str, dict],
) -> list[Issue]:
    issues: list[Issue] = []
    for xf in transformers:
        name = xf["_name"]
        code_name = xf.get("xfmrcode", "")
        code = xfmr_codes.get(code_name)
        if code is None:
            continue

        conns = _parse_conns(code.get("conns", ""))
        if len(conns) < 2:
            continue

        buses_str = xf.get("buses", "")
        if not buses_str:
            continue
        windings = _parse_buses(buses_str)
        if len(windings) < 2:
            continue

        phases_count = int(xf.get("phases", 1))

        primary_terminals   = windings[0][1]
        secondary_terminals = windings[1][1]

        for winding_idx, (conn, (bus, terminals)) in enumerate(
            zip(conns, windings), start=1
        ):
            if conn == "delta":
                if len(terminals) < 2:
                    # Single-wire delta: a 1-phase transformer where the delta spans
                    # only one conductor (e.g. Phase=A only).  In this case the primary
                    # and secondary terminal numbers are identical — this is valid OpenDSS
                    # modelling.  Only flag when primary and secondary terminals differ,
                    # which indicates a two-phase section whose primary is missing a
                    # terminal.
                    if set(primary_terminals) == set(secondary_terminals):
                        continue  # single-wire delta — valid
                    issues.append(Issue(
                        rule="2c",
                        asset=name,
                        message=(
                            f"winding {winding_idx} is delta but bus '{bus}' "
                            f"has only {len(terminals)} terminal(s) (need >=2);"
                            f"primary terminals {primary_terminals} differ from "
                            f"secondary {secondary_terminals}, suggesting a "
                            "two-phase section with a missing primary terminal"
                        ),
                    ))
            elif conn in ("wye", "wye_grounded", "wyeg") and phases_count == 1:
                if len(terminals) != 1:
                    issues.append(Issue(
                        rule="2c",
                        asset=name,
                        message=(
                            f"winding {winding_idx} is single-phase wye but bus '{bus}' "
                            f"has {len(terminals)} terminal(s) (need exactly 1)"
                        ),
                    ))
    return issues


# ─── Rule PHASE: delta/wye minimum phase-count consistency ─────────────────

_PHASE_TERMINALS = {1, 2, 3}


def _check_phase_consistency(
    transformers: list[dict],
    xfmr_codes: dict[str, dict],
) -> list[Issue]:
    """
    Rule PHASE: phase-count consistency between a winding's connection type and
    its terminal count:

        Delta, nominal 3-phase or 2-phase equipment -> >= 3 phase terminals
        Delta, nominal 1-phase equipment             -> >= 2 phase terminals
        Wye,   nominal N-phase equipment             -> exactly N phase terminals

    A delta winding always spans at least 2 line phases; a 2-unit open-delta
    bank still touches all 3 line phases even though it's built from 2 units.
    Wye windings carry exactly as many conductors as their nominal phase count
    (the `Phases=` value on the transformer).

    Skips the legitimate "single-wire delta" case (primary and secondary share
    the exact same single terminal) already permitted by rule 2c — that is
    valid modelling, not a missing-phase data issue.
    """
    issues: list[Issue] = []
    for xf in transformers:
        name = xf["_name"]
        code_name = xf.get("xfmrcode", "")
        code = xfmr_codes.get(code_name)
        if code is None:
            continue

        conns = _parse_conns(code.get("conns", ""))
        if len(conns) < 2:
            continue

        buses_str = xf.get("buses", "")
        if not buses_str:
            continue
        windings = _parse_buses(buses_str)
        if len(windings) < 2:
            continue

        try:
            nominal_phase_count = int(xf.get("phases", 1))
        except (TypeError, ValueError):
            continue

        primary_phase_terminals = {t for t in windings[0][1] if t in _PHASE_TERMINALS}
        secondary_phase_terminals = {t for t in windings[1][1] if t in _PHASE_TERMINALS}
        # write.py always writes a delta winding's own terminal first (e.g.
        # DELTA_PHASE_PAIR_TERMINALS' ".1.2" for phase A) — the specific
        # terminal _expand_delta_regulator_autotransformer's series winding
        # must reuse, not just any member of the primary's pair.
        primary_own_terminal = windings[0][1][0] if windings[0][1] else None

        winding_labels = ["primary", "secondary", "tertiary"]
        for winding_idx, (conn, (bus, terminals)) in enumerate(zip(conns, windings)):
            actual_terminals = {t for t in terminals if t in _PHASE_TERMINALS}
            actual = len(actual_terminals)
            label = (
                winding_labels[winding_idx]
                if winding_idx < len(winding_labels)
                else f"winding {winding_idx + 1}"
            )

            if conn == "delta":
                required = 3 if nominal_phase_count >= 2 else 2
                if actual < required:
                    if required == 2 and primary_phase_terminals == secondary_phase_terminals:
                        continue  # single-wire delta — valid, see rule 2c
                    # Autotransformer series winding (write.py's
                    # _expand_delta_regulator_autotransformer, active-phase
                    # case): its "far" terminal is a temporary node (4/5/6)
                    # tying back to the primary via a jumper Reactor, not a
                    # second real phase — so it only ever carries its own
                    # one real phase terminal, and that terminal always
                    # matches the primary's. A genuine missing-phase data
                    # gap would instead show 0 real terminals, or a real
                    # terminal that *doesn't* match the primary's.
                    all_terminals = {t for t in terminals}
                    has_aux_node = bool(all_terminals - _PHASE_TERMINALS)
                    if (
                        winding_idx == 1
                        and required == 2
                        and actual == 1
                        and has_aux_node
                        and actual_terminals == {primary_own_terminal}
                    ):
                        continue
                    issues.append(Issue(
                        rule="PHASE",
                        asset=name,
                        message=(
                            f"{label} winding is delta with nominal {nominal_phase_count}-phase "
                            f"equipment but bus '{bus}' has only {sorted(actual_terminals)} "
                            f"phase terminal(s) — expected >= {required}"
                        ),
                    ))
            elif conn in ("wye", "wye_grounded", "wyeg"):
                required = nominal_phase_count
                if actual != required:
                    issues.append(Issue(
                        rule="PHASE",
                        asset=name,
                        message=(
                            f"{label} winding is wye with nominal {nominal_phase_count}-phase "
                            f"equipment but bus '{bus}' has {sorted(actual_terminals)} "
                            f"phase terminal(s) — expected exactly {required}"
                        ),
                    ))
    return issues


# ─── Asset coverage: every CYME source asset must end up modeled ──────────

# Devices are matched by DeviceNumber against the OpenDSS file that type is
# written to. Regulators share Transformers.dss with plain transformers but
# are split into up to 3 phase transformers (DeviceNumber_A/_B/_C) - handled
# by the suffix check in _check_asset_coverage rather than a separate file.
_ASSET_COVERAGE_DEVICE_FILES: dict[str, str] = {
    "Transformer": "Transformers.dss",
    "Regulator":   "Transformers.dss",
    "Fuse":        "Fuses.dss",
    "Switch":      "Switches.dss",
    "Recloser":    "Reclosers.dss",
    "Capacitor":   "Capacitors.dss",
}


def _check_asset_coverage(
    output_path: Path,
    device_numbers_by_category: dict[str, set[str]],
    line_section_ids: set[str],
) -> tuple[list[Issue], dict]:
    """Cross-reference every CYME source asset against the OpenDSS output.

    Covers devices (transformers, regulators, fuses, switches, reclosers,
    capacitors - matched by DeviceNumber) and plain line/cable segments
    (matched by SectionID, since CYME line SETTING rows carry no
    DeviceNumber). Loads are intentionally excluded: a single source
    DeviceNumber can fan out into several per-phase Loads.dss entries via
    CUSTOMER LOADS, which this DeviceNumber-based reconciliation can't
    resolve reliably.
    """
    issues: list[Issue] = []
    modeled_name_cache: dict[str, set[str]] = {}
    source_total = 0
    modeled_total = 0

    for category, device_numbers in device_numbers_by_category.items():
        dss_file = _ASSET_COVERAGE_DEVICE_FILES.get(category)
        if not device_numbers or dss_file is None:
            continue
        if dss_file not in modeled_name_cache:
            modeled_name_cache[dss_file] = {
                obj["_name"] for obj in _load_dss(output_path / dss_file)
            }
        modeled_names = modeled_name_cache[dss_file]

        for dn in sorted(device_numbers):
            source_total += 1
            found = dn in modeled_names or any(
                f"{dn}_{suffix}" in modeled_names for suffix in ("A", "B", "C")
            )
            if found:
                modeled_total += 1
            else:
                issues.append(Issue(
                    rule="COVERAGE",
                    asset=dn,
                    message=f"{category} in CYME source but not found in {dss_file}",
                ))

    if line_section_ids:
        modeled_lines = {obj["_name"] for obj in _load_dss(output_path / "Lines.dss")}
        for sid in sorted(line_section_ids):
            source_total += 1
            # A cable stacked with another device (switch/fuse/recloser/regulator/
            # transformer) on the same section is modeled as "<sid>_cable" - see
            # cyme_mapper._map_device_cable - to avoid colliding with that device's own
            # Line/Switch name in the shared OpenDSS Line namespace.
            if sid in modeled_lines or f"{sid}_cable" in modeled_lines:
                modeled_total += 1
            else:
                issues.append(Issue(
                    rule="COVERAGE",
                    asset=sid,
                    message="Line/cable section in CYME source but not found in Lines.dss",
                ))

    stats = {
        "Source assets":    source_total,
        "Modeled assets":   modeled_total,
        "Unmodeled assets": source_total - modeled_total,
    }
    return issues, stats


# ─── Rule 2e: DeviceNumber naming ──────────────────────────────────────────

def _check_asset_naming(
    elements: list[dict],
    all_device_numbers: set[str],
) -> list[Issue]:
    issues: list[Issue] = []
    for elem in elements:
        name = elem["_name"]
        # Strip regulator phase suffix _A / _B / _C
        base_name = _REG_SUFFIX_RE.sub("", name)
        if base_name not in all_device_numbers and name not in all_device_numbers:
            issues.append(Issue(
                rule="2e",
                asset=name,
                message=(
                    f"name '{name}' not found in source DeviceNumbers — "
                    "may be named by SectionID or EqID_SectionID"
                ),
            ))
    return issues


# ─── Rule 2f: no intermediate buses in transformers ─────────────────────────

def _connected_buses(elements: list[dict]) -> set[str]:
    """Lower-cased names of every bus the given line-like elements connect to."""
    return {
        _parse_bus(element[key])[0].lower()
        for element in elements
        for key in ("bus1", "bus2")
        if element.get(key)
    }


def _check_intermediate_buses(transformers: list[dict], known_buses: set[str]) -> list[Issue]:
    """
    Flag transformer buses that look generated and lead nowhere.

    The name alone proves nothing: CYME nodes can be named "node_5_12", and the
    reader deliberately adds "<bus>_primary" buses when it puts parallel
    branches in series. known_buses (lower case) holds the CYME nodes and the
    buses connected to another element; only names outside it are spurious.
    """
    issues: list[Issue] = []
    for xf in transformers:
        name = xf["_name"]
        buses_str = xf.get("buses", "")
        if not buses_str:
            continue
        for bus, _ in _parse_buses(buses_str):
            if _INTERMEDIATE_RE.search(bus) and bus.lower() not in known_buses:
                issues.append(Issue(
                    rule="2f",
                    asset=name,
                    message=f"bus '{bus}' looks like a spurious intermediate bus",
                ))
    return issues


# ─── Rule 2g: Units=ft ──────────────────────────────────────────────────────

def _check_device_units(devices: list[dict]) -> list[Issue]:
    issues: list[Issue] = []
    for dev in devices:
        units = dev.get("units", "").lower()
        if units and units != "ft":
            issues.append(Issue(
                rule="2g",
                asset=dev["_name"],
                message=f"Units={dev.get('units')} — expected ft",
            ))
    return issues


# ─── Rule 2h: fuse / switch / recloser phase coverage ──────────────────────

def _check_device_phase_coverage(
    devices: list[dict],
    section_id_map: dict,
    device_to_section: dict,
) -> list[Issue]:
    issues: list[Issue] = []
    for dev in devices:
        name = dev["_name"]
        section_id = device_to_section.get(name)
        if section_id is None:
            continue
        section = section_id_map.get(section_id, section_id_map.get(str(section_id)))
        if section is None:
            continue
        to_node = str(section.get("ToNodeID", ""))
        required_phases = _downstream_phases(to_node, section_id_map)
        if not required_phases:
            continue

        # Extract actual terminals from Bus1 (terminal digits apply to all phases of the element)
        bus1_str = dev.get("bus1", "")
        _, terminals = _parse_bus(bus1_str)
        actual_phases = {_TERM_TO_PHASE[t] for t in terminals if t in _TERM_TO_PHASE}

        missing = required_phases - actual_phases
        if missing:
            issues.append(Issue(
                rule="2h",
                asset=name,
                message=(
                    f"carries phases {sorted(actual_phases)} but downstream bus '{to_node}' "
                    f"requires {sorted(required_phases)} — missing {sorted(missing)}"
                ),
            ))
    return issues


# ─── Rule 2i: delta-secondary includes all downstream phases ────────────────

def _check_delta_secondary_phases(
    transformers: list[dict],
    xfmr_codes: dict[str, dict],
    section_id_map: dict,
    device_to_section: dict,
    reactors: list[dict] | None = None,
) -> list[Issue]:
    # Phase terminals a regulator-bank Reactor actually delivers at a given
    # bus — write.py's _expand_delta_regulator_autotransformer emits one
    # per phase that isn't modeled as a Transformer winding at all: the
    # active phase's jumper (ties its series winding back to the primary)
    # and every inactive phase's plain bypass. Neither ever shows up on a
    # Transformer's own winding terminals, so a phase one of them covers
    # must not be flagged "missing" below just because the Transformer
    # itself doesn't carry it.
    reactor_covered_terminals: dict[str, set[int]] = defaultdict(set)
    for reactor in reactors or []:
        bus2_str = reactor.get("bus2", "")
        if not bus2_str:
            continue
        bus, terms = _parse_bus(bus2_str)
        reactor_covered_terminals[bus].update(t for t in terms if t in _PHASE_TERMINALS)

    issues: list[Issue] = []
    for xf in transformers:
        name = xf["_name"]
        code_name = xf.get("xfmrcode", "")
        code = xfmr_codes.get(code_name)
        if code is None:
            continue

        conns = _parse_conns(code.get("conns", ""))
        if len(conns) < 2 or conns[1] != "delta":
            continue  # only care about delta secondary

        buses_str = xf.get("buses", "")
        if not buses_str:
            continue
        windings = _parse_buses(buses_str)
        if len(windings) < 2:
            continue

        secondary_bus_name = windings[1][0]
        secondary_terminals = set(windings[1][1])

        # Strip regulator suffix from name to look up source section
        base_name = _REG_SUFFIX_RE.sub("", name)
        section_id = device_to_section.get(base_name) or device_to_section.get(name)
        if section_id is None:
            continue
        section = section_id_map.get(section_id)
        if section is None:
            continue
        # The secondary bus in DSS should match ToNodeID
        to_node = str(section.get("ToNodeID", ""))

        required_phases = _downstream_phases(to_node, section_id_map)
        required_terminals = {_PHASE_TO_TERM[p] for p in required_phases if p in _PHASE_TO_TERM}

        missing = (
            required_terminals
            - secondary_terminals
            - reactor_covered_terminals.get(secondary_bus_name, set())
        )
        if missing:
            missing_phases = [_TERM_TO_PHASE[t] for t in sorted(missing)]
            issues.append(Issue(
                rule="2i",
                asset=name,
                message=(
                    f"delta secondary bus '{secondary_bus_name}' has terminals "
                    f"{sorted(secondary_terminals)} but downstream requires phases "
                    f"{missing_phases} (terminals {sorted(missing)})"
                ),
            ))
    return issues


# ─── Rule VS: voltage source BasekV and pu ─────────────────────────────────

def _check_voltage_source(
    network_file: Path,
    master_path: Path,
) -> list[Issue]:
    """
    Rule VS: Verify that the OpenDSS Circuit BasekV and pu match the CYME
    [SOURCE EQUIVALENT] Voltage and OperatingVoltage1 fields.

    Expected:
        BasekV = Voltage  (nominal L-L kV, e.g. 13.2)
        pu     = OperatingVoltage1 / (Voltage / sqrt(3))
    """
    issues: list[Issue] = []

    # --- Read CYME SOURCE EQUIVALENT ---
    try:
        from open_grid_harbor.readers.cyme.utils import read_cyme_data
        src_df = read_cyme_data(str(network_file), "SOURCE EQUIVALENT")
        if src_df.empty:
            return issues
    except Exception as exc:
        logger.warning(f"[VS] Cannot read SOURCE EQUIVALENT: {exc}")
        return issues

    # NodeID → {nominal_ll, op_v1}
    src_map: dict[str, dict] = {}
    for _, row in src_df.iterrows():
        node_id = str(row.get("NodeID", "")).strip()
        if not node_id or node_id in ("nan", "None", ""):
            continue
        try:
            nominal_ll = float(row["Voltage"]) if "Voltage" in row.index else 0.0
        except (ValueError, TypeError):
            nominal_ll = 0.0
        try:
            op_v1 = float(row["OperatingVoltage1"]) if "OperatingVoltage1" in row.index else 0.0
        except (ValueError, TypeError):
            op_v1 = 0.0
        src_map[node_id] = {"nominal_ll": nominal_ll, "op_v1": op_v1}

    if not src_map or not master_path.exists():
        return issues

    # --- Read the "New Circuit." line from Master.dss ---
    circuit_obj: Optional[dict] = None
    circuit_name = ""
    for line in master_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip().lower().startswith("new circuit."):
            circuit_obj = _parse_dss_object(line)
            if circuit_obj:
                circuit_name = circuit_obj["_name"]
            break

    if circuit_obj is None:
        return issues

    try:
        basekv_dss = float(circuit_obj.get("basekv", 0))
    except (ValueError, TypeError):
        basekv_dss = 0.0
    try:
        pu_dss = float(circuit_obj.get("pu", 1.0))
    except (ValueError, TypeError):
        pu_dss = 1.0

    # Match circuit name to source NodeID (case-insensitive)
    src = src_map.get(circuit_name)
    if src is None:
        for k, v in src_map.items():
            if k.lower() == circuit_name.lower():
                src = v
                break

    if src is None:
        logger.warning(f"[VS] No SOURCE EQUIVALENT entry for circuit '{circuit_name}'")
        return issues

    nominal_ll = src["nominal_ll"]
    op_v1 = src["op_v1"]

    if nominal_ll > 0:
        if abs(basekv_dss - nominal_ll) > _BASEKV_TOL:
            issues.append(Issue(
                rule="VS",
                asset=f"Circuit.{circuit_name}",
                message=(
                    f"BasekV={basekv_dss:.4f} kV but SOURCE EQUIVALENT Voltage={nominal_ll:.4f} kV — "
                    f"BasekV should equal the nominal L-L system voltage"
                ),
            ))

    if nominal_ll > 0 and op_v1 > 0:
        expected_pu = op_v1 / (nominal_ll / _SQRT3)
        if abs(pu_dss - expected_pu) > _PU_TOL:
            issues.append(Issue(
                rule="VS",
                asset=f"Circuit.{circuit_name}",
                message=(
                    f"pu={pu_dss:.5f} but expected {expected_pu:.5f} "
                    f"(OperatingVoltage1={op_v1:.4f} / (Voltage/sqrt(3))={nominal_ll/_SQRT3:.4f})"
                ),
            ))

    return issues


# ─── Power flow check ───────────────────────────────────────────────────────
#
# The solve itself lives in open_grid_harbor.powerflow.solve_master() —
# validate_powerflow() below takes an already-solved AltDSS engine so the
# model is only ever solved once per run (previously dss_validator and
# powerflow.py each ran their own independent altdss.NewContext()/Solve()).


def _pf_mismatches_from_rows(
    load_mismatch_rows: list[dict], pv_mismatch_rows: list[dict]
) -> list[PFMismatch]:
    """Builds this report's PFMismatch list from open_grid_harbor.powerflow.
    build_powerflow_summary's own already-filtered load_mismatch_rows/
    pv_mismatch_rows — the exact same rows power_flow_results.xlsx's
    "X load mismatch(es)" log line and warnings.xlsx's load_mismatch/
    gen_mismatch sheets are built from, so this report's own count can never
    silently disagree with those again (see this module's own docstring for
    the real regression that happened before this shared-rows approach
    replaced an independently-thresholded recompute here).
    """
    mismatches: list[PFMismatch] = []

    for row in load_mismatch_rows:
        kw, p = row["kW"], row["P"]
        kvar, q = row["kvar"], row["Q"]
        p_err = abs(kw - p) / max(abs(kw), 1e-9)
        q_err = abs(kvar - q) / max(abs(kvar), 1e-9)
        mismatches.append(PFMismatch(
            kind="LOAD",
            name=row["Load"],
            bus=row["Bus"],
            detail=(
                f"P {kw:.2f}→{p:.2f} kW ({p_err*100:.1f}%)  "
                f"Q {kvar:.2f}→{q:.2f} kvar ({q_err*100:.1f}%)"
            ),
        ))

    for row in pv_mismatch_rows:
        pmpp, p = row["Pmpp"], row["P"]
        p_err = abs(abs(pmpp) - abs(p)) / max(abs(pmpp), 1e-9)
        mismatches.append(PFMismatch(
            kind="PV",
            name=row["PVSystem"],
            bus=row["Bus"],
            detail=f"Pmpp {pmpp:.2f}→{p:.2f} kW ({p_err*100:.1f}%)",
        ))

    return mismatches


def _check_delta_single_phase_lines(pf_engine) -> list[dict]:
    """Every single-phase Line-family element (a plain Line, or a
    Fuse/Switch/Recloser — all written as `Line` with no distinct OpenDSS
    class of their own, see powerflow.line_device_types) sitting on a
    delta-connected bus, as a phase-coverage issue.

    An ungrounded delta system has no neutral to return current through, so
    a genuine single-phase tap off one always needs >= 2 phase conductors —
    the same "Phase consistency" symptom
    open_grid_harbor.readers.cyme.cyme_mapper._apply_phase_consistency
    already warns about for a transformer's own delta winding, just showing
    up one hop further downstream on whatever's actually carrying current
    away from it. Reader-time phase-consistency recovery only ever traces
    the CYME source's own section graph, so it catches a missing companion
    phase when some *other* nearby section still records it — but it can't
    catch a gap that's uniform across the whole reachable CYME graph (the
    same one conductor recorded everywhere, with nothing anywhere to trace
    to). This is that same gap's necessary downstream consequence, caught
    here instead against the compiled/solved model, where regulator
    reactor-bridges and every other topology quirk are already resolved.

    Uses _trace_connections (open_grid_harbor.powerflow) — the same
    connection-type trace asset_inventory.csv's own `connection` column is
    built from — rather than re-deriving delta/wye per bus here, so this
    always agrees with what a human reviewing asset_inventory.csv already
    sees for that bus.

    Returns issues in the exact same shape
    graph_validator.check_phase_coverage_dss's own "line_extra_phase"/
    "load_missing_phase" issues use — meant to be appended onto
    ValidationResult.graph_result["phase_issues"] (see validate_powerflow)
    so this reaches warnings.xlsx's phase_coverage_issues sheet and the
    API's warnings.phaseCoverageIssues field the same way those do, not just
    the free-text report. Each issue is also logged as a warning here (same
    dual pattern check_phase_coverage_dss itself uses), for
    validation_report.txt's own WARNINGS tail. Never changes the model,
    never affects the verdict — reporting only.
    """
    from open_grid_harbor.powerflow import _trace_connections, regulator_transformer_names
    from open_grid_harbor.validation.graph_validator import _bus_name, _phases_from_bus_spec

    connection_by_bus = _trace_connections(pf_engine, regulator_transformer_names(pf_engine))

    issues: list[dict] = []
    for a in pf_engine.PDElement:
        if a._cls_name != "Line" or int(a.Phases) != 1:
            continue
        bus = _bus_name(a.Bus1).lower()
        if connection_by_bus.get(bus) != "delta":
            continue
        phases = sorted(_phases_from_bus_spec(a.Bus1))
        msg = (
            f"Phase consistency: line {a.Name} is on delta-connected bus '{bus}' with "
            f"only phase {phases} defined — a delta connection needs >= 2 phase "
            "conductors. Source CYME data may be incomplete."
        )
        logger.warning(msg)
        issues.append({
            "issue_type": "delta_single_phase",
            "asset": a.Name,
            "asset_type": "Line",
            "bus": bus,
            "phases_problem": phases,
            "phases_reference": [],
            "message": msg,
        })
    return issues


# ─── Report renderer ────────────────────────────────────────────────────────
#
# Three renderers share one header/footer shape:
#   render_conversion_report  - ISSUES only (validate_conversion() result)
#   render_powerflow_report   - POWER FLOW + TOPOLOGY only (validate_powerflow()
#                                result), used when the power flow
#                                runs on its own against an
#                                already-converted project
#   render_combined_report    - everything, for the chained convert->powerflow
#                                flow (see merge_results()) - same shape as the
#                                original single-pass report

def _render_header(result: ValidationResult, source_path: Optional[Path], output_path: Path) -> list[str]:
    lines: list[str] = []
    w = lines.append
    w("=" * 70)
    w("VALIDATION REPORT")
    w("=" * 70)
    w(f"Circuit  : {result.circuit}")
    w(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if source_path is not None:
        w(f"Source   : {source_path}")
    w(f"Output   : {output_path}")
    w("")
    w(f"VERDICT: {result.verdict}")
    w("")
    return lines


def _render_issues_summary(result: ValidationResult, lines: list[str]) -> None:
    w = lines.append
    for k, v in result.stats.items():
        w(f"  {k:<28}: {v}")
    w(f"  {'Total issues':<28}: {len(result.issues)}")


def _render_issues_block(result: ValidationResult, lines: list[str]) -> None:
    w = lines.append
    if result.issues:
        w("ISSUES")
        w("-" * 40)
        for issue in result.issues:
            w(f"  {issue}")
        w("")


def _render_pf_summary(result: ValidationResult, lines: list[str]) -> None:
    w = lines.append
    if result.pf_skipped:
        w(f"  {'PF converged':<28}: NOT RUN (Master.dss not found)")
    elif result.pf_converged is None:
        w(f"  {'PF converged':<28}: NOT RUN")
    else:
        w(f"  {'PF converged':<28}: {'Yes' if result.pf_converged else 'NO — FAIL'}")

    load_mm = [m for m in result.pf_mismatches if m.kind == "LOAD"]
    pv_mm   = [m for m in result.pf_mismatches if m.kind == "PV"]
    # No fixed "(>X%)" in these labels — the actual thresholds live in one
    # place now (open_grid_harbor.powerflow's LOAD_KW_THRESHOLD/
    # LOAD_KVAR_THRESHOLD/PV_PMPP_THRESHOLD, an OR of two different
    # percentages for loads), so a single hardcoded number here would just
    # be wrong for whichever threshold didn't trip a given row — see this
    # module's own docstring for the real inconsistency that caused.
    w(f"  {'Load mismatches':<28}: {len(load_mm)}")
    w(f"  {'PV mismatches':<28}: {len(pv_mm)}")
    w(f"  {'Topology issues':<28}: {len(result.graph_result.get('loops', []))} loop(s), "
      f"{len(result.graph_result.get('isolated', []))} isolated bus(es)")
    w(f"  {'Phase coverage issues':<28}: {len(result.graph_result.get('phase_issues', []))}")


def _render_pf_blocks(result: ValidationResult, lines: list[str]) -> None:
    w = lines.append

    if result.pf_converged is False:
        w("POWER FLOW")
        w("-" * 40)
        w("  [PF-FAIL] Power flow did not converge")
        w("")
    elif result.pf_mismatches:
        w("POWER FLOW")
        w("-" * 40)
        for mm in result.pf_mismatches:
            w(f"  {mm}")
        w("")

    gr = result.graph_result
    if gr:
        w("TOPOLOGY (graph validator — AltDSS-derived)")
        w("-" * 40)
        for loop in gr.get("loops", []):
            preview = " → ".join(loop[:6]) + (" → …" if len(loop) > 6 else "")
            w(f"  [LOOP] {preview}")
        isolated = gr.get("isolated", [])
        if isolated:
            w(f"  [ISOLATED] {len(isolated)} bus(es) — first 10: {isolated[:10]}")
        isolated_tie_fed = gr.get("isolated_tie_fed", [])
        if isolated_tie_fed:
            w(
                f"  [ISOLATED-TIE] {len(isolated_tie_fed)} bus(es) only reachable through a "
                f"currently-open switch — first 10: {isolated_tie_fed[:10]}"
            )
        for issue in gr.get("phase_issues", [])[:20]:
            w(f"  {issue['message']}")
        if not gr.get("loops") and not isolated and not isolated_tie_fed and not gr.get("phase_issues"):
            w("  All topology checks passed")
        w("")


def _render_warnings_block(warnings: Optional[list[str]], lines: list[str]) -> None:
    # Every logger.warning() emitted during the relevant phase, in the order
    # they occurred - not just the rule violations above. Kept at the end so
    # the rule-based sections stay quick to scan while still surfacing
    # everything for a deep look.
    w = lines.append
    if warnings:
        w("WARNINGS")
        w("-" * 40)
        for msg in warnings:
            w(f"  {msg}")
        w("")


def render_conversion_report(
    result: ValidationResult,
    source_path: Path,
    output_path: Path,
    warnings: Optional[list[str]] = None,
) -> str:
    """Render a validate_conversion() result: SUMMARY + ISSUES + WARNINGS only
    — no power-flow/topology sections, since that check hasn't run yet.
    """
    lines = _render_header(result, Path(source_path), Path(output_path))
    w = lines.append
    w("SUMMARY")
    w("-" * 40)
    _render_issues_summary(result, lines)
    w(f"  {'Warnings':<28}: {len(warnings or [])}")
    w("")
    _render_issues_block(result, lines)
    _render_warnings_block(warnings, lines)
    w("=" * 70)
    return "\n".join(lines)


def render_powerflow_report(
    result: ValidationResult,
    output_path: Path,
    warnings: Optional[list[str]] = None,
) -> str:
    """Render a validate_powerflow() result: SUMMARY + POWER FLOW + TOPOLOGY +
    WARNINGS only — no ISSUES section, since conversion-fidelity checks aren't
    run by validate_powerflow(). Used for the standalone power-flow
    report (powerflow_validation_report.txt).
    """
    lines = _render_header(result, None, Path(output_path))
    w = lines.append
    w("SUMMARY")
    w("-" * 40)
    _render_pf_summary(result, lines)
    w(f"  {'Warnings':<28}: {len(warnings or [])}")
    w("")
    _render_pf_blocks(result, lines)
    _render_warnings_block(warnings, lines)
    w("=" * 70)
    return "\n".join(lines)


def render_combined_report(
    result: ValidationResult,
    source_path: Optional[Path],
    output_path: Path,
    warnings: Optional[list[str]] = None,
) -> str:
    """Render a merge_results() result: everything, same shape as the original
    single-pass report — used for the chained convert->powerflow flow.
    ``source_path`` may be None (when the original CYME source directory isn't
    available).
    """
    lines = _render_header(result, Path(source_path) if source_path is not None else None, Path(output_path))
    w = lines.append
    w("SUMMARY")
    w("-" * 40)
    _render_issues_summary(result, lines)
    _render_pf_summary(result, lines)
    w(f"  {'Warnings':<28}: {len(warnings or [])}")
    w("")
    _render_issues_block(result, lines)
    _render_pf_blocks(result, lines)
    _render_warnings_block(warnings, lines)
    w("=" * 70)
    return "\n".join(lines)


# ─── Top-level entry points ─────────────────────────────────────────────────

def validate_conversion(
    source_path: Path,
    output_path: Path,
) -> ValidationResult:
    """
    Run the CYME/DSS-static conversion-fidelity checks for one converted
    circuit: transformer terminals (2c), phase consistency (PHASE),
    intermediate buses (2f), device units (2g), asset naming (2e), device
    phase coverage (2h), delta-secondary phases (2i), asset coverage
    (COVERAGE), and voltage source (VS).

    Does not solve the model or run any power-flow/topology checks — see
    validate_powerflow() for those, and merge_results() to combine both into
    one report.

    Parameters
    ----------
    source_path  : directory containing Network.txt and Equipment.txt
    output_path  : directory containing the generated DSS files

    Returns a ValidationResult with pf_skipped=True (power flow not run here).
    """
    source_path  = Path(source_path)
    output_path  = Path(output_path)
    network_file = resolve_source_file(source_path, "Network.txt")
    equip_file   = resolve_source_file(source_path, "Equipment.txt")

    result = ValidationResult(
        circuit=output_path.name,
        pf_skipped=True,
    )

    # ── Load DSS output files ─────────────────────────────────
    # Transformers.dss also carries the near-zero-impedance Reactor elements
    # write.py's _expand_delta_regulator_autotransformer writes alongside a
    # delta regulator's Transformer (the active phase's jumper back to the
    # primary bus, and every inactive phase's plain bypass — see there).
    # Split them out by DSS class (_type) here rather than downstream in
    # every individual check: a Reactor was never a CYME source device with
    # its own DeviceNumber (so it must not join the transformer-terminal/
    # asset-naming checks below), but it does carry real phase connectivity
    # a delta secondary's own winding terminals don't show — see
    # reactors' use in _check_delta_secondary_phases.
    transformers_and_reactors = _load_dss(output_path / "Transformers.dss")
    transformers = [
        obj for obj in transformers_and_reactors if obj.get("_type", "").lower() == "transformer"
    ]
    reactors = [
        obj for obj in transformers_and_reactors if obj.get("_type", "").lower() == "reactor"
    ]
    fuses        = _load_dss(output_path / "Fuses.dss")
    switches     = _load_dss(output_path / "Switches.dss")
    reclosers    = _load_dss(output_path / "Reclosers.dss")
    all_devices  = fuses + switches + reclosers

    # Build XfmrCode lookup: name → parsed dict
    xfmr_code_objs = _load_dss(output_path / "TransformerCodes.dss")
    xfmr_codes = {obj["_name"]: obj for obj in xfmr_code_objs}

    result.stats = {
        "Transformers checked": len(transformers),
        "Fuses checked":        len(fuses),
        "Switches checked":     len(switches),
        "Reclosers checked":    len(reclosers),
    }

    # ── Checks that need only DSS output ─────────────────────
    result.issues += _check_transformer_terminals(transformers, xfmr_codes)
    result.issues += _check_phase_consistency(transformers, xfmr_codes)
    result.issues += _check_device_units(all_devices)

    # ── Checks that need CYME source ─────────────────────────
    source = _load_source(network_file, equip_file)

    lines = _load_dss(output_path / "Lines.dss")
    known_buses = _connected_buses(lines + all_devices + reactors)
    if source is not None:
        known_buses |= source["node_ids"]
    result.issues += _check_intermediate_buses(transformers, known_buses)

    if source is not None:
        sid_map    = source["section_id_map"]
        dev_to_sec = source["device_to_section"]
        all_dns    = source["all_device_numbers"]

        result.issues += _check_asset_naming(transformers + all_devices, all_dns)
        result.issues += _check_device_phase_coverage(all_devices, sid_map, dev_to_sec)
        result.issues += _check_delta_secondary_phases(
            transformers, xfmr_codes, sid_map, dev_to_sec, reactors
        )

        coverage_issues, coverage_stats = _check_asset_coverage(
            output_path,
            source["device_numbers_by_category"],
            source["line_section_ids"],
        )
        result.issues += coverage_issues
        result.stats.update(coverage_stats)
    else:
        logger.warning(
            "[VAL] Source files not available — checks 2e, 2h, 2i, COVERAGE skipped"
        )

    # ── Voltage source check ──────────────────────────────────
    master = output_path / "Master.dss"
    result.issues += _check_voltage_source(network_file, master)

    # Log summary to console
    issue_count = len(result.issues)
    logger.info(
        f"[VAL] {result.circuit}: conversion verdict={result.verdict}  issues={issue_count}"
    )
    if result.issues:
        for issue in result.issues:
            logger.warning(f"[VAL] {issue}")

    return result


def validate_powerflow(
    output_path: Path,
    pf_engine,
    solve_failed: bool = False,
    load_mismatch_rows: list[dict] | None = None,
    pv_mismatch_rows: list[dict] | None = None,
) -> ValidationResult:
    """
    Run the opendss-model checks — power-flow convergence, load/PV mismatch,
    and grid topology (radiality, isolation, phase coverage) — against an
    already-solved AltDSS engine (see ``open_grid_harbor.powerflow.
    solve_master``, which owns the actual solve so the model is only ever
    solved once per run).

    Unlike validate_conversion(), this never reads the CYME source files, so
    it can run standalone against a previously-converted project.

    Parameters
    ----------
    output_path  : directory containing the generated DSS files (for the
                   ValidationResult's ``circuit`` name only)
    pf_engine    : an already-solved altdss context, or None if the solve
                   didn't happen (missing Master.dss, or a solver crash —
                   see ``solve_failed``)
    solve_failed : True when ``pf_engine`` is None *because the solver
                   raised* (see ``powerflow.SolveResult.error``), as opposed
                   to Master.dss simply not existing yet. A genuine solver
                   crash must fail the verdict the same way a
                   solved-but-non-convergent model does — pf_skipped=True
                   alone does not affect ``ValidationResult.verdict``, so
                   without this a crashed solve would silently read as PASS.
    load_mismatch_rows, pv_mismatch_rows : the *same* rows
                   open_grid_harbor.powerflow.build_powerflow_summary
                   already computed for this exact solve (its own
                   PowerFlowSummary.load_mismatch_rows/pv_mismatch_rows) —
                   see _pf_mismatches_from_rows for why this report builds
                   its PFMismatch list from those instead of re-deriving
                   them here. Defaults to no mismatches (not a fallback
                   recompute) when omitted, e.g. a direct/standalone call
                   that never ran build_powerflow_summary at all.
    """
    output_path = Path(output_path)
    result = ValidationResult(circuit=output_path.name)

    if pf_engine is None:
        if solve_failed:
            logger.warning("[VAL] Power flow solver failed — treated as non-convergent (FAIL)")
            result.pf_converged = False
            result.pf_skipped = False
        else:
            logger.warning("[VAL] No solved AltDSS engine available — power flow validation skipped")
            result.pf_skipped = True
        return result

    result.pf_converged = bool(pf_engine.Solution.Converged)
    result.pf_skipped = False
    result.pf_mismatches = _pf_mismatches_from_rows(load_mismatch_rows or [], pv_mismatch_rows or [])

    try:
        from open_grid_harbor.validation.graph_validator import validate_topology_dss
        topology_result = validate_topology_dss(pf_engine)
    except Exception as exc:
        logger.warning(f"[PF] Topology check on solved AltDSS model failed: {exc}")
        topology_result = {}

    if topology_result:
        # Radiality/isolation/phase-coverage computed on the compiled/solved
        # AltDSS model reflect the exact topology (incl. switch states) that
        # produced the PF solution.
        result.graph_result["loops"] = topology_result["loops"]
        result.graph_result["isolated"] = topology_result["isolated"]
        result.graph_result["isolated_tie_fed"] = topology_result["isolated_tie_fed"]
        result.graph_result["phase_issues"] = topology_result["phase_issues"]

    # Same phase_issues bucket check_phase_coverage_dss (above) already
    # populates — a delta-connected single-phase line is exactly as much a
    # phase-coverage problem as a line/load short a phase it needs, just
    # caught by a different signal (connection type, not reachability), so
    # it belongs in the same warnings.xlsx sheet / API field rather than a
    # separate one a caller would also have to know to check.
    result.graph_result["phase_issues"] = (
        result.graph_result.get("phase_issues", []) + _check_delta_single_phase_lines(pf_engine)
    )

    mm_count = len(result.pf_mismatches)
    logger.info(
        f"[VAL] {result.circuit}: powerflow verdict={result.verdict}  pf_mismatches={mm_count}"
    )

    return result


def merge_results(conversion: ValidationResult, powerflow: ValidationResult) -> ValidationResult:
    """Combine a validate_conversion() result and a validate_powerflow()
    result into one ValidationResult whose verdict reflects both — same shape
    as the original single-pass report, for the chained convert->powerflow
    flow. Pass the merged result to render_combined_report().
    """
    return ValidationResult(
        circuit=conversion.circuit or powerflow.circuit,
        issues=list(conversion.issues),
        pf_converged=powerflow.pf_converged,
        pf_skipped=powerflow.pf_skipped,
        pf_mismatches=list(powerflow.pf_mismatches),
        stats={**conversion.stats, **powerflow.stats},
        graph_result=dict(powerflow.graph_result),
    )
