from collections import defaultdict
from copy import deepcopy
from io import TextIOWrapper
from pathlib import Path
import re
import time
from typing import Any

# Matches a Z1 or Z0 parameter (with bracket, paren, or plain-float value)
_VSOURCE_IMP_RE = re.compile(
    r'\s+Z[01]=(?:\[[^\]]*\]|\([^)]*\)|\S+)', re.IGNORECASE
)
# Extracts the element name from a "new Vsource.<name> ..." string.
_VSOURCE_NAME_RE = re.compile(r'new Vsource\.(\S+)', re.IGNORECASE)
# Marker used in controller names for inactive regulator phases
_REG_CTRL_INACTIVE = "_DISABLED"


def _pin_stiff_source_impedance(dss_string: str) -> str:
    """Pin a Vsource string's Z1/Z0 to a near-zero stiff-source value,
    while keeping the actual computed impedances as an inline comment for
    reference.

    A near-zero source impedance keeps the source-bus voltage effectively
    equal to pu*BasekV regardless of downstream loading (ideal voltage
    source) without leaving Z1/Z0 unset entirely. Applies to every source
    (primary or secondary - see _format_vsource_string), not just the one
    promoted to `New Circuit`.
    """
    z_params = re.findall(
        r'Z[01]=(?:\[[^\]]*\]|\([^)]*\)|\S+)', dss_string, re.IGNORECASE
    )

    def _pin_stiff_impedance(match: re.Match) -> str:
        key = match.group(0).lstrip().split("=", 1)[0].upper()
        if key == "Z1":
            return " Z1=[0.0001 0.0001]"
        return " Z0=[0.0001, 0.0001]"

    dss_string = _VSOURCE_IMP_RE.sub(_pin_stiff_impedance, dss_string)
    if z_params:
        dss_string = dss_string.rstrip("\n") + " !" + " ".join(z_params) + "\n"
    return dss_string


def _format_vsource_string(dss_string: str) -> str:
    """Pin Z1/Z0 (see _pin_stiff_source_impedance) and replace 'new Vsource'
    with 'Clear/New Circuit', promoting this source to be THE circuit's
    defining reference — then immediately disable the nameless implicit
    Vsource that `New Circuit` itself creates and re-declare the exact same
    source as its own, properly named `New Vsource` element instead.

    `New Circuit.<name> Bus1=... ...` sets the *circuit's* name correctly,
    but the Vsource element it implicitly creates behind the scenes is
    hardcoded by the OpenDSS engine to always be named literally "source" —
    never the circuit's name, and never renameable after the fact (`Edit`
    can change an element's properties, not its name). Left alone, every
    downstream reader that looks up a source *element* by name — asset
    inventory, the per-circuit summary/voltage/power results' "circuit_id"
    grouping (open_grid_harbor.powerflow._trace_circuit_ids and friends),
    the graph's source-node labeling — reports the literal string "source"
    for whichever source got promoted here, instead of its real name (e.g.
    "st_mat"), while every other, non-promoted source in a multi-source
    model keeps its real name. Disabling the placeholder and adding a real,
    identically-configured, enabled Vsource under the real name fixes that
    for every one of those readers at once, since they already all skip
    disabled sources when picking "the" energizing source for a bus (see
    _trace_circuit_ids's own module comment, written expecting exactly this
    shape) — Powers()/Currents() are never queried on the disabled one
    either (powerflow.py's power_elements filter), avoiding the "Error 327
    ... GetCurrents for Element: source ... Access violation" crash that
    querying a disabled circuit element can otherwise trigger.

    Only ever call this for a single, chosen "primary" source per circuit
    (see write()'s primary_source_name) - `New Circuit` (like the `Clear`
    prepended to it) discards any circuit state declared before it, so
    calling this for more than one source in the same Master.dss silently
    drops every earlier source and the components already attached to it.
    A model with additional, independent sources (e.g. several CYME [SOURCE
    EQUIVALENT] entries) must keep every source besides the primary one as a
    plain `New Vsource` element instead, added into the one real circuit.

    One edge case falls back to the plain historical behavior (`New
    Circuit` alone, no disable/re-declare): a source whose own real name is
    *already* literally "source" — e.g. reading a project this same writer
    (or an older version of it, before this disable/re-declare fix existed)
    already produced, where the promoted source's engine name round-trips
    back as "source" (see readers/opendss/components/sources.py). There's
    no different name to move it to, and re-declaring `New Vsource.source`
    would collide with the disabled implicit one this same function just
    created — confirmed directly: OpenDSS reports "(#266) Duplicate new
    element definition: Vsource.source. Element being redefined."
    """
    dss_string = _pin_stiff_source_impedance(dss_string)
    circuit_line = dss_string.replace("new Vsource", "Clear\n\nNew Circuit")

    name_match = _VSOURCE_NAME_RE.search(dss_string)
    source_name = name_match.group(1) if name_match else ""
    if source_name.lower() == "source":
        return circuit_line

    return circuit_line + "Edit Vsource.source Enabled=No\n" + dss_string

from pydantic import ValidationError as PydanticValidationError

from infrasys import NonSequentialTimeSeries, SingleTimeSeries
from altdss_schema import altdss_models
from gdm.distribution.components import (
    DistributionVoltageSource,
    DistributionComponentBase,
    DistributionTransformer,
    DistributionBranchBase,
    MatrixImpedanceSwitch,
    DistributionBus,
    DistributionRegulator,
)
from gdm.distribution.equipment import (
    ConcentricCableEquipment,
    BareConductorEquipment,
)
from loguru import logger

from open_grid_harbor.writers.abstract_writer import AbstractWriter
from open_grid_harbor.enumerations import OpenDSSFileTypes
import open_grid_harbor.writers.opendss as opendss_mapper
from open_grid_harbor.constants import (
    LL_LN_CONVERSION_FACTOR,
    INLINED_EQUIPMENT_CLASSES,
    SOLVER_MAX_CONTROL_ITER,
    SOLVER_MAX_ITERATIONS,
)
from open_grid_harbor.writers.opendss.opendss_mapper import OpenDSSMapper


class Writer(AbstractWriter):
    @staticmethod
    def _normalize_dss_string(dss_string: str) -> str:
        """Normalize enum-style unit tokens emitted by altdss_schema.

        OpenDSS expects plain unit strings (for example, ``m``), but some
        schema objects currently emit enum-qualified values (for example,
        ``LengthUnit.m``). Strip the enum prefix in the final DSS text.
        """

        return re.sub(r"\bLengthUnit\.([A-Za-z_][A-Za-z0-9_]*)\b", r"\1", dss_string)

    def _get_dss_string(self, model_map: Any) -> str:
        # Example model_map is instance of DistributionBusMapper
        altdss_class = getattr(altdss_models, model_map.altdss_name)
        # Example altdss_class is Bus
        altdss_object = altdss_class.model_validate(model_map.opendss_dict)
        if model_map.altdss_composition_name is not None:
            altdss_composition_class = getattr(altdss_models, model_map.altdss_composition_name)
            try:
                altdss_composition_object = altdss_composition_class(altdss_object)
                dss_string = altdss_composition_object.dumps_dss()
            except (PydanticValidationError, ValueError):
                # Fallback for altdss_schema composition classes whose RootModel
                # validator is incompatible with Pydantic ≥ 2.11 (e.g. Storage).
                if hasattr(altdss_composition_class, "dict_dumps_dss"):
                    dss_string = altdss_composition_class.dict_dumps_dss(model_map.opendss_dict)
                else:
                    raise
        else:
            dss_string = altdss_object.dumps_dss()
        return self._normalize_dss_string(dss_string)

    def _clone_mapper_like(self, model_map: Any, opendss_dict: dict[str, Any]) -> Any:
        clone = type("MapperClone", (), {})()
        clone.altdss_name = model_map.altdss_name
        clone.altdss_composition_name = model_map.altdss_composition_name
        clone.opendss_file = model_map.opendss_file
        clone.substation = getattr(model_map, "substation", "")
        clone.feeder = getattr(model_map, "feeder", "")
        clone.opendss_dict = opendss_dict
        return clone

    def _get_bus_phase_tokens(self, bus_entry: str) -> list[str]:
        parts = bus_entry.split(".")
        if len(parts) <= 1:
            return []
        return [token for token in parts[1:] if token]

    def _bus_for_single_phase(self, bus_entry: str, phase_token: str) -> str:
        parts = bus_entry.split(".")
        if len(parts) <= 1:
            return f"{bus_entry}.{phase_token}"

        base = parts[0]
        existing_tokens = [token for token in parts[1:] if token]
        grounded = [token for token in existing_tokens if token == "0"]
        phase_and_ground = [phase_token, *grounded]
        return base + "".join(f".{token}" for token in phase_and_ground)

    def _should_expand_two_phase_transformer(self, model_map: Any) -> bool:
        if model_map.altdss_composition_name != "Transformer":
            return False

        phases = model_map.opendss_dict.get("Phases")
        buses = model_map.opendss_dict.get("Bus", [])
        if phases != 2 or not buses:
            return False

        phase_tokens = self._get_bus_phase_tokens(buses[0])
        phase_tokens = [token for token in phase_tokens if token != "0"]
        return len(phase_tokens) == 2

    def _expand_transformer_model_for_phase(
        self,
        model_map: Any,
        phase_token: str,
        original_name: str,
        original_xfmr_code: str | None,
        buses: list[str],
    ):
        model_dict = deepcopy(model_map.opendss_dict)
        model_dict["Name"] = f"{original_name}_{phase_token}"
        model_dict["Phases"] = 1
        model_dict["Bus"] = [
            self._bus_for_single_phase(bus_entry, phase_token) for bus_entry in buses
        ]
        if original_xfmr_code:
            model_dict["XfmrCode"] = f"{original_xfmr_code}_{phase_token}"
        return self._clone_mapper_like(model_map, model_dict), model_dict["Name"]

    def _convert_equipment_kvs_for_single_phase(self, equipment_dict: dict[str, Any]):
        if "kV" not in equipment_dict or "Conn" not in equipment_dict:
            return

        converted_kvs = []
        for kv, conn in zip(equipment_dict["kV"], equipment_dict["Conn"]):
            if str(conn).lower() == "delta":
                converted_kvs.append(kv)
            else:
                converted_kvs.append(kv / LL_LN_CONVERSION_FACTOR)
        equipment_dict["kV"] = converted_kvs

    def _expand_transformer_equipment_for_phase(
        self,
        equipment_map: Any,
        phase_token: str,
        original_xfmr_code: str | None,
    ):
        equipment_dict = deepcopy(equipment_map.opendss_dict)
        equipment_name = equipment_dict.get("Name", original_xfmr_code)
        if equipment_name:
            equipment_dict["Name"] = f"{equipment_name}_{phase_token}"
        equipment_dict["Phases"] = 1
        # Two-phase OpenDSS entries are split to single-phase. Convert
        # non-delta winding kVs from LL to LN to keep voltage semantics.
        self._convert_equipment_kvs_for_single_phase(equipment_dict)
        return self._clone_mapper_like(equipment_map, equipment_dict)

    def _expand_two_phase_transformer_outputs(
        self, model: Any, model_map: Any, equipment_map: Any | None
    ) -> tuple[list[Any], list[Any], dict[str, str]]:
        if not self._should_expand_two_phase_transformer(model_map):
            return [model_map], [equipment_map] if equipment_map is not None else [], {}

        buses = model_map.opendss_dict.get("Bus", [])
        phase_tokens = self._get_bus_phase_tokens(buses[0])
        phase_tokens = [token for token in phase_tokens if token != "0"]

        original_name = model_map.opendss_dict.get("Name", "Transformer")
        original_xfmr_code = model_map.opendss_dict.get("XfmrCode")

        expanded_model_maps = []
        expanded_equipment_maps = []
        phase_to_transformer_name = {}

        for phase_token in phase_tokens:
            expanded_model_map, expanded_name = self._expand_transformer_model_for_phase(
                model_map,
                phase_token,
                original_name,
                original_xfmr_code,
                buses,
            )
            phase_to_transformer_name[phase_token] = expanded_name
            expanded_model_maps.append(expanded_model_map)

            if equipment_map is not None:
                expanded_equipment_maps.append(
                    self._expand_transformer_equipment_for_phase(
                        equipment_map,
                        phase_token,
                        original_xfmr_code,
                    )
                )

        return expanded_model_maps, expanded_equipment_maps, phase_to_transformer_name

    # Node numbers this driver assigns a delta regulator's active phase to
    # model it as an OpenDSS autotransformer (see
    # _expand_delta_regulator_autotransformer) — 4/5/6 for own terminal 1/2/3
    # respectively. Never a real CYME phase (only 1/2/3 are) — purely a
    # temporary/internal terminal, same convention
    # validation.graph_validator._phases_from_bus_spec/_add_raw_edge already
    # know to drop rather than treat as real topology.
    _DELTA_REGULATOR_AUX_NODE: dict[str, str] = {"1": "4", "2": "5", "3": "6"}

    # Near-zero series reactance (ohms) for the jumper Reactor tying an
    # active phase's series winding back to the primary bus, and for the
    # bypass Reactor standing in for an inactive phase — same near-ideal
    # value used elsewhere for a deliberately-negligible series impedance.
    _REGULATOR_JUMPER_X_OHMS = 0.0001

    def _delta_regulator_winding_nodes(
        self, model: Any, model_map: Any
    ) -> tuple[str, str, str, str] | None:
        """(own_node, pair_node, primary_bus_name, secondary_bus_name) for a
        single-phase, delta-connected regulator winding, or None if `model`
        isn't one.

        A regulator is always emitted Phases=1 regardless of its primary
        connection (DistributionRegulatorMapper.map_winding_phases) — a
        delta-connected one's Bus entries carry two real phase terminals
        (e.g. ".1.2", from DELTA_PHASE_PAIR_TERMINALS), a wye-connected
        one's carries one (e.g. ".1"). That terminal-count difference is
        what tells the two apart here; own_node/pair_node are exactly those
        two terminals off the *secondary* winding (primary and secondary
        always carry the same pair — see the CYME reader's map_equipment,
        secondary_conn = primary_conn).
        """
        if not isinstance(model, DistributionRegulator):
            return None
        if model_map.opendss_dict.get("Phases") != 1:
            return None
        buses = model_map.opendss_dict.get("Bus", [])
        if len(buses) != 2:
            return None
        primary_tokens = self._get_bus_phase_tokens(buses[0])
        secondary_tokens = self._get_bus_phase_tokens(buses[1])
        if len(secondary_tokens) != 2 or secondary_tokens != primary_tokens:
            return None
        own_node, pair_node = secondary_tokens
        if own_node not in self._DELTA_REGULATOR_AUX_NODE:
            return None
        return own_node, pair_node, buses[0].split(".", 1)[0], buses[1].split(".", 1)[0]

    def _is_regulator_phase_active(self, model: Any) -> bool:
        """True if `model` (a DistributionRegulator) has at least one
        controller CYME itself actually activated for this phase — see the
        CYME reader's map_active_phases/is_active and
        RegulatorController._INACTIVE_MARKER/_REG_CTRL_INACTIVE, the same
        "_DISABLED"-in-the-name convention the plain Enabled=No path below
        already keys off of.
        """
        controllers = getattr(model, "controllers", None) or []
        return any(_REG_CTRL_INACTIVE not in controller.name for controller in controllers)

    def _make_reactor_map(self, template_map: Any, name: str, bus1: str, bus2: str) -> Any:
        reactor_map = self._clone_mapper_like(
            template_map,
            {
                "Name": name,
                "Bus1": bus1,
                "Bus2": bus2,
                "Phases": 1,
                "Z": complex(0.0, self._REGULATOR_JUMPER_X_OHMS),
            },
        )
        # altdss_schema's Reactor RootModel validator currently rejects a
        # freshly-validated Reactor_ZRcurveLcurve the same way it rejects
        # Storage (see the PydanticValidationError/ValueError fallback in
        # _get_dss_string) — dict_dumps_dss, which that fallback already
        # calls, formats Z= correctly regardless.
        reactor_map.altdss_name = "Reactor_ZRcurveLcurve"
        reactor_map.altdss_composition_name = "Reactor"
        return reactor_map

    def _expand_delta_regulator_autotransformer(
        self, model: Any, model_map: Any, equipment_map: Any | None
    ) -> tuple[list[Any], list[Any], dict[str, str], bool] | None:
        """Realize a delta-connected regulator's active phase as an OpenDSS
        autotransformer instead of an isolated two-winding transformer, and
        an inactive phase as a plain near-zero-impedance bypass with no
        Transformer at all. Returns None (the caller falls back to
        _expand_two_phase_transformer_outputs unchanged) for anything that
        isn't a delta regulator winding — a wye-connected regulator and
        every non-regulator transformer are both untouched by this.

        OpenDSS has no native autotransformer/regulator object. Modeling a
        delta regulator as two fully isolated windings — the pre-existing
        behavior, still used here for a wye-connected regulator and for
        every *inactive* phase of a delta one (see below) — overstates its
        series impedance: all of the line-through current has to cross both
        windings' full leakage impedance, when a real regulator only
        inserts its much smaller series/buck-boost winding's impedance into
        that path. Modeling it as an autotransformer instead fixes that:
        winding 2 (the series winding) is rated at only the fraction of
        line voltage its own tap range needs to cover — MaxTap=1/MinTap=-1
        so its full -100%..+100% own-winding swing covers exactly that
        range — with its "far" terminal tied back to the primary bus
        through a near-zero-impedance jumper Reactor rather than a second,
        fully isolated bus. Verified directly against a real feeder to bring
        the OpenDSS solve much closer to CYME's own reported source power
        and regulated-bus voltage than the isolated-winding model did.

        Only CYME's own *active* phase (PhaseON — see
        _is_regulator_phase_active) gets this treatment: CYME itself only
        ever taps that one phase (confirmed against a real CYME regulator
        report — a 3-phase-labeled unit with TapA=14, TapB=0, TapC=0), so an
        inactive phase was never a series-impedance device to begin with,
        just a fixed, untapped connection — modeling a second
        autotransformer for it would be pure invention with nothing in the
        source data to justify it. It gets no Transformer/XfmrCode and no
        RegControl (there would be nothing for one to attach to), just a
        matching bypass Reactor straight from the primary to the secondary
        bus, so the phase still carries current/voltage through this
        regulator's location.

        Returns (model_maps_to_write, equipment_maps_to_write,
        phase_to_transformer_name, skip_controllers).
        phase_to_transformer_name is always {} — a regulator is never split
        into several differently-named transformers the way
        _expand_two_phase_transformer_outputs splits a two-phase one, so the
        caller's default controller_xfmr_name = model.name already resolves
        correctly. skip_controllers is True only for the inactive-phase
        case.
        """
        context = self._delta_regulator_winding_nodes(model, model_map)
        if context is None:
            return None

        own_node, pair_node, primary_bus, secondary_bus = context
        aux_node = self._DELTA_REGULATOR_AUX_NODE[own_node]
        xfmr_name = model_map.opendss_dict.get("Name", getattr(model, "name", ""))

        if not self._is_regulator_phase_active(model):
            bypass = self._make_reactor_map(
                model_map,
                f"{xfmr_name}_bypass",
                f"{primary_bus}.{own_node}",
                f"{secondary_bus}.{own_node}",
            )
            return [bypass], [], {}, True

        active_model_map = self._clone_mapper_like(model_map, deepcopy(model_map.opendss_dict))
        active_model_map.opendss_dict["Bus"] = [
            f"{secondary_bus}.{own_node}.{pair_node}",
            f"{secondary_bus}.{own_node}.{aux_node}",
        ]

        jumper = self._make_reactor_map(
            model_map,
            f"{xfmr_name}_jumper",
            f"{primary_bus}.{own_node}",
            f"{secondary_bus}.{aux_node}",
        )

        expanded_equipment_maps = []
        if equipment_map is not None:
            equipment_dict = deepcopy(equipment_map.opendss_dict)
            max_tap = equipment_dict.get("MaxTap")
            min_tap = equipment_dict.get("MinTap")
            kv = equipment_dict.get("kV")
            taps = equipment_dict.get("Tap")
            if (
                isinstance(max_tap, list) and len(max_tap) == 2
                and isinstance(min_tap, list) and len(min_tap) == 2
                and isinstance(kv, list) and len(kv) == 2
                and isinstance(taps, list) and len(taps) == 2
            ):
                # How far winding 2's own tap range (CYME's real MaxBuck/
                # MaxBoost, via the reader's map_equipment) needs to reach
                # past neutral, on either side — the larger of the two so a
                # -1..+1 swing covers both. A standard symmetric +-10%
                # regulator makes this 0.10, matching the 4.8kV/0.48kV
                # (exactly 1/10th) split verified against a real feeder.
                half_range = max(max_tap[1] - 1.0, 1.0 - min_tap[1])
                kv[1] = kv[0] * half_range
                max_tap[1] = 1.0
                min_tap[1] = -1.0
                taps[1] = 0.0
            expanded_equipment_maps.append(self._clone_mapper_like(equipment_map, equipment_dict))

        return [active_model_map, jumper], expanded_equipment_maps, {}, False

    def prepare_folder(self, output_path):
        directory = Path(output_path)
        files_to_remove = directory.rglob("*.dss")
        for dss_file in files_to_remove:
            logger.debug(f"Deleting existing file {dss_file}")
            dss_file.unlink()

    def _get_voltage_bases(self) -> list[float]:
        voltage_bases = []
        buses: list[DistributionBus] = list(self.system.get_components(DistributionBus))
        for bus in buses:
            voltage_bases.append(
                bus.rated_voltage.to("kilovolt").magnitude
                if bus.voltage_type == "line-to-line"
                else bus.rated_voltage.to("kilovolt").magnitude * LL_LN_CONVERSION_FACTOR
            )
        return list(set(voltage_bases))

    def write(  # noqa
        self,
        output_path: Path = Path("./"),
        separate_substations: bool = True,
        separate_feeders: bool = True,
        profile_type: type[NonSequentialTimeSeries | SingleTimeSeries] = SingleTimeSeries,
    ):
        self.profile_type = profile_type
        base_redirect = set()
        feeders_redirect = defaultdict(set)
        substations_redirect = defaultdict(set)

        # A CYME model can declare more than one independent voltage source
        # (e.g. several [SOURCE EQUIVALENT] entries - one real subtransmission
        # source plus a local Thevenin equivalent per substation). OpenDSS
        # only supports one `New Circuit` per Master.dss (see
        # _format_vsource_string), so exactly one source - the one with the
        # highest rated bus voltage, i.e. the genuine upstream source rather
        # than a local downstream equivalent - gets promoted to `New Circuit`;
        # every other source is written as a plain `New Vsource` element
        # added into that same circuit instead.
        voltage_sources = list(self.system.get_components(DistributionVoltageSource))
        primary_source_name = None
        if voltage_sources:
            primary_source_name = max(
                voltage_sources, key=lambda s: s.bus.rated_voltage.to("kilovolt").magnitude
            ).name

        self.prepare_folder(output_path)
        component_types = self.system.get_component_types()

        seen_equipment = set()
        seen_controller = set()
        seen_profile = set()

        output_folder = output_path
        output_redirect = Path("")
        self._write_profiles(output_path, seen_profile, output_redirect, base_redirect)
        for component_type in component_types:
            # Example component_type is DistributionBus

            # system.get_component_types() returns every class ever stored in
            # the system, including equipment/controller/support classes
            # (PhaseLoadEquipment, WindingEquipment, DistributionFeeder, ...)
            # that are attached to and written via an owning component (e.g. a
            # Load's equipment via DistributionLoadMapper.map_equipment), not
            # written as their own top-level OpenDSS object. Skip those here
            # rather than warning about a "missing" mapper that was never
            # supposed to exist for them.
            if not issubclass(component_type, DistributionComponentBase) and component_type not in (
                BareConductorEquipment,
                ConcentricCableEquipment,
            ):
                continue

            components = self.system.get_components(component_type)
            if component_type is DistributionVoltageSource:
                # `New Circuit` (see _format_vsource_string) must be the
                # very first command written -
                # OpenDSS has no active circuit to add a plain `new Vsource`
                # element to until one exists. self.system.get_components()
                # doesn't guarantee any particular order, so without this,
                # a secondary source iterated before the primary one would
                # get written first, producing "You Must Create a circuit
                # first" (confirmed directly on a real multi-source model).
                components = sorted(
                    components, key=lambda model: model.name != primary_source_name
                )

            mapper_name = component_type.__name__ + "Mapper"
            # Example mapper_name is string DistributionBusMapper
            if not hasattr(opendss_mapper, mapper_name):
                logger.warning(f"Mapper {mapper_name} not found. Skipping")
                continue

            logger.debug(f"Mapping components in {mapper_name}...")
            mapper = getattr(opendss_mapper, mapper_name)

            # Timed per component_type, same granularity as the CYME
            # reader's own timing (see readers/cyme/reader.py's read()).
            # `components` is a generator (self.system.get_components), so
            # the row count has to be tallied as it's consumed below rather
            # than len()'d afterward.
            component_type_start = time.perf_counter()
            row_count = 0

            # Example mapper is class DistributionBusMapper
            for model in components:
                row_count += 1
                # Example model is instance of DistributionBus
                if not isinstance(model, DistributionComponentBase) and not (
                    isinstance(model, BareConductorEquipment)
                    or isinstance(model, ConcentricCableEquipment)
                ):
                    continue

                if hasattr(model, "equipment") and model.equipment is None:
                    logger.warning(
                        f"Skipping {model.__class__.__name__} {getattr(model, 'name', '')} - no equipment data"
                    )
                    continue

                model_map = mapper(model, self.system)
                model_map.populate_opendss_dictionary()

                # Skip components with empty mappings (e.g., unused intermediate buses)
                if not model_map.opendss_dict:
                    continue

                equipment_map = None
                controller_outputs = []

                if hasattr(model, "equipment"):
                    equipment_class_name = model.equipment.__class__.__name__
                    equipment_mapper_name = equipment_class_name + "Mapper"
                    if not hasattr(opendss_mapper, equipment_mapper_name):
                        if equipment_class_name not in INLINED_EQUIPMENT_CLASSES:
                            logger.warning(
                                f"Equipment Mapper {equipment_mapper_name} not found. Skipping"
                            )
                    else:
                        equipment_mapper = getattr(opendss_mapper, equipment_mapper_name)
                        equipment_map = equipment_mapper(model.equipment, self.system)
                        equipment_map.populate_opendss_dictionary()

                delta_regulator_outputs = self._expand_delta_regulator_autotransformer(
                    model, model_map, equipment_map
                )
                if delta_regulator_outputs is not None:
                    (
                        model_maps_to_write,
                        equipment_maps_to_write,
                        phase_to_transformer_name,
                        skip_controllers,
                    ) = delta_regulator_outputs
                else:
                    (
                        model_maps_to_write,
                        equipment_maps_to_write,
                        phase_to_transformer_name,
                    ) = self._expand_two_phase_transformer_outputs(model, model_map, equipment_map)
                    skip_controllers = False

                if hasattr(model, "controllers") and not skip_controllers:
                    for controller in model.controllers:
                        controller_mapper_name = controller.__class__.__name__ + "Mapper"
                        if not hasattr(opendss_mapper, controller_mapper_name):
                            logger.warning(
                                f"Controller Mapper {controller_mapper_name} not found. Skipping"
                            )
                        else:
                            controller_mapper = getattr(opendss_mapper, controller_mapper_name)
                            controller_xfmr_name = model.name
                            if phase_to_transformer_name:
                                controlled_phase = getattr(
                                    controller.controlled_phase,
                                    "value",
                                    str(controller.controlled_phase),
                                )
                                controller_phase = OpenDSSMapper.phase_map.get(
                                    controlled_phase, ""
                                ).lstrip(".")
                                if controller_phase in phase_to_transformer_name:
                                    controller_xfmr_name = phase_to_transformer_name[
                                        controller_phase
                                    ]
                                else:
                                    controller_xfmr_name = next(
                                        iter(phase_to_transformer_name.values())
                                    )

                            controller_map = controller_mapper(
                                controller, controller_xfmr_name, self.system
                            )
                            controller_map.populate_opendss_dictionary()
                            controller_dss_string = self._get_dss_string(controller_map)
                            # Inactive regulator phase controllers are marked with _DISABLED
                            # in their name. Strip the marker and append Enabled=No so all
                            # three phases get a RegControl entry but only active ones run.
                            if _REG_CTRL_INACTIVE in controller_dss_string:
                                controller_dss_string = controller_dss_string.replace(
                                    _REG_CTRL_INACTIVE, ""
                                )
                                controller_dss_string = (
                                    controller_dss_string.rstrip("\n") + " Enabled=No\n"
                                )
                            controller_outputs.append((controller_map, controller_dss_string))

                output_folder = output_path
                output_folder, output_redirect = self._build_directory_structure(
                    separate_substations,
                    separate_feeders,
                    output_path,
                    model_map,
                    output_redirect,
                    output_folder,
                )

                for equipment_map_to_write in equipment_maps_to_write:
                    equipment_dss_string = self._get_dss_string(equipment_map_to_write)
                    feeder_substation_equipment = (
                        model_map.substation + model_map.feeder + equipment_dss_string
                    )
                    if feeder_substation_equipment not in seen_equipment:
                        seen_equipment.add(feeder_substation_equipment)
                        with open(
                            output_folder / equipment_map_to_write.opendss_file,
                            "a",
                            encoding="utf-8",
                        ) as fp:
                            fp.write(equipment_dss_string)

                for controller_map, controller_dss_string in controller_outputs:
                    feeder_substation_controller = (
                        model_map.substation + model_map.feeder + controller_dss_string
                    )
                    if feeder_substation_controller not in seen_controller:
                        seen_controller.add(feeder_substation_controller)
                        with open(
                            output_folder / controller_map.opendss_file, "a", encoding="utf-8"
                        ) as fp:
                            fp.write(controller_dss_string)

                for model_map_to_write in model_maps_to_write:
                    dss_string = self._get_dss_string(model_map_to_write)
                    if dss_string.startswith("new Vsource"):
                        if model.name == primary_source_name:
                            dss_string = _format_vsource_string(dss_string)
                        else:
                            dss_string = _pin_stiff_source_impedance(dss_string)
                    if model_map_to_write.opendss_file == "Solar.dss":
                        pass
                    if model_map_to_write.opendss_file == "Storage.dss":
                        pass

                    # TODO: Check that there aren't multiple voltage sources for the same master file
                    with open(
                        output_folder / model_map_to_write.opendss_file, "a", encoding="utf-8"
                    ) as fp:
                        fp.write(dss_string)

                if (
                    model_map.opendss_file == OpenDSSFileTypes.MASTER_FILE.value
                    or model_map.opendss_file == OpenDSSFileTypes.COORDINATE_FILE.value
                ):
                    continue

                if separate_substations and separate_feeders:
                    substations_redirect[model_map.substation].add(
                        Path(model_map.feeder) / model_map.opendss_file
                    )
                    for equipment_map_to_write in equipment_maps_to_write:
                        substations_redirect[model_map.substation].add(
                            Path(model_map.feeder) / equipment_map_to_write.opendss_file
                        )
                    for controller_map, _ in controller_outputs:
                        substations_redirect[model_map.substation].add(
                            Path(model_map.feeder) / controller_map.opendss_file
                        )

                elif separate_substations:
                    substations_redirect[model_map.substation].add(Path(model_map.opendss_file))
                    for equipment_map_to_write in equipment_maps_to_write:
                        substations_redirect[model_map.substation].add(
                            Path(equipment_map_to_write.opendss_file)
                        )
                    for controller_map, _ in controller_outputs:
                        substations_redirect[model_map.substation].add(
                            Path(controller_map.opendss_file)
                        )

                if separate_feeders:
                    combined_feeder_sub = Path(model_map.substation) / Path(model_map.feeder)
                    if combined_feeder_sub not in feeders_redirect:
                        feeders_redirect[combined_feeder_sub] = set()
                    feeders_redirect[combined_feeder_sub].add(Path(model_map.opendss_file))
                    for equipment_map_to_write in equipment_maps_to_write:
                        feeders_redirect[combined_feeder_sub].add(
                            Path(equipment_map_to_write.opendss_file)
                        )
                    for controller_map, _ in controller_outputs:
                        feeders_redirect[combined_feeder_sub].add(
                            Path(controller_map.opendss_file)
                        )

                base_redirect.add(output_redirect / model_map.opendss_file)
                for equipment_map_to_write in equipment_maps_to_write:
                    base_redirect.add(output_redirect / equipment_map_to_write.opendss_file)
                for controller_map, _ in controller_outputs:
                    base_redirect.add(output_redirect / controller_map.opendss_file)

            logger.info(
                f"  Wrote {mapper_name} ({row_count} row(s)) in "
                f"{time.perf_counter() - component_type_start:.2f}s"
            )

        self._write_base_master(base_redirect, output_folder)
        self._write_substation_master(substations_redirect)
        self._write_feeder_master(feeders_redirect)

    def _write_profiles(
        self, output_folder, seen_profile: set, output_redirect, base_redirect
    ) -> dict[str, dict[str, list[str]]]:
        all_profiles = []
        profile_type = None
        for component in self.system.iter_all_components():
            profiles = self.system.list_time_series(component, time_series_type=self.profile_type)
            profile_data = []
            for profile in profiles:
                if profile_type is None:
                    profile_type = profile.__class__

                if not issubclass(profile.__class__, profile_type):
                    msg = (
                        f"Profile {profile} is not of type {profile_type}. OpenDSS conversion "
                        + "requires all profiles to be of the same type. Please check your data model."
                    )
                    raise ValueError(msg)

                profile_data.append(
                    {
                        "profile": profile,
                        "metadata": self.system.list_time_series_metadata(component, profile.name),
                    }
                )
            if profile_data:
                profile_map = opendss_mapper.ProfileMapper(component, profile_data, self.system)
                profile_map.populate_opendss_dictionary()
                model_text = self._get_dss_string(profile_map)
                all_profiles.append(model_text)
                profile_id = profile_map.substation + profile_map.feeder + model_text
                if profile_id not in seen_profile:
                    seen_profile.add(profile_id)
                    with open(
                        output_folder / profile_map.opendss_file, "a", encoding="utf-8"
                    ) as fp:
                        fp.write(model_text)

                if profile_map is not None:
                    base_redirect.add(output_redirect / profile_map.opendss_file)

        return all_profiles

    def _build_directory_structure(
        self,
        separate_substations,
        separate_feeders,
        output_path,
        model_map,
        output_redirect,
        output_folder,
    ):
        if separate_substations:
            output_folder = Path(output_path, model_map.substation)
            output_redirect = Path(model_map.substation)
            output_folder.mkdir(exist_ok=True)
        else:
            output_folder.mkdir(exist_ok=True)

        if separate_feeders:
            output_folder /= model_map.feeder
            output_redirect /= model_map.feeder
            output_folder.mkdir(exist_ok=True)

        return output_folder, output_redirect

    def _write_switch_status(self, file_handler: TextIOWrapper):
        switches: list[MatrixImpedanceSwitch] = list(
            self.system.get_components(MatrixImpedanceSwitch)
        )
        for switch in switches:
            if not switch.is_closed[0]:
                file_handler.write(f"open line.{switch.name}\n")

    def _write_switch_config_file(self, output_folder: Path) -> bool:
        """Write all switch open/close status commands to their own SwitchConfig.dss.

        Returns True if any status commands were written (i.e. at least one
        switch is open), so the caller knows whether to redirect to it.
        """
        switch_config_file = output_folder / OpenDSSFileTypes.SWITCH_CONFIG_FILE.value
        with open(switch_config_file, "w", encoding="utf-8") as file_handler:
            self._write_switch_status(file_handler)
        if switch_config_file.stat().st_size == 0:
            switch_config_file.unlink()
            return False
        return True

    def _write_base_master(self, base_redirect, output_folder):
        # Only use Masters that have a voltage source, and hence already written.
        #
        # A CYME model can legitimately declare more than one [SOURCE
        # EQUIVALENT] entry - e.g. one real subtransmission source plus a
        # separate local Thevenin equivalent injected at each substation's
        # own head bus (seen on real feeders with dozens of such entries).
        # These are independent islands, each already energized by its own
        # DistributionVoltageSource/Vsource element once written, so OpenDSS
        # can solve all of them together in one `Solve` - there's no need
        # for (and no correct way to pick) a single global "the" source bus.
        # gdm.DistributionSystem.get_source_bus() hard-requires exactly one
        # source and raises otherwise, so build the per-source SourceMeter
        # list locally instead of calling it.
        sources = list(self.system.get_components(DistributionVoltageSource))
        source_meters = []
        for source in sources:
            bus = source.bus
            equipment = self.system.get_bus_connected_components(bus.name, DistributionTransformer)
            if equipment:
                equipment_type = "Transformer"
                equipment_name = equipment[0].name
            else:
                equipment = self.system.get_bus_connected_components(
                    bus.name, DistributionBranchBase
                )
                if equipment:
                    equipment_type = "Line"
                    equipment_name = equipment[0].name
                else:
                    equipment_type = None
                    equipment_name = None
            if equipment_type:
                meter_name = "SourceMeter" if len(sources) == 1 else f"SourceMeter_{bus.name}"
                source_meters.append((meter_name, equipment_type, equipment_name))

        if self._write_switch_config_file(output_folder):
            base_redirect.add(Path(OpenDSSFileTypes.SWITCH_CONFIG_FILE.value))

        file_order = [file_type.value for file_type in OpenDSSFileTypes]
        master_file = output_folder / OpenDSSFileTypes.MASTER_FILE.value
        if master_file.is_file():
            master_file = output_folder / OpenDSSFileTypes.MASTER_FILE.value
            with open(master_file, "a") as base_master:
                # TODO: provide ordering so LineCodes before Lines
                for file in file_order:
                    for dss_file in base_redirect:
                        if dss_file.name == file:
                            if (master_file.parent / dss_file).exists():
                                base_master.write("redirect " + str(dss_file))
                                base_master.write("\n")
                                break
                for meter_name, equipment_type, equipment_name in source_meters:
                    base_master.write(
                        f"New EnergyMeter.{meter_name} element={equipment_type}.{equipment_name}\n"
                    )
                base_master.write(f"Set Voltagebases={self._get_voltage_bases()}\n")
                base_master.write("calcv\n")
                # Match this driver's own solver settings (see
                # open_grid_harbor.powerflow.redirect_and_solve) directly
                # in the written Master.dss too — OpenDSS's stock defaults
                # (MaxIterations=15, MaxControlIter=10) are tuned for small,
                # well-conditioned circuits and can report DID NOT CONVERGE
                # on a real feeder that would otherwise solve fine, whether
                # this model is later solved through this driver's own
                # pipeline or by opening Master.dss directly in OpenDSS.
                base_master.write(f"Set MaxIterations={SOLVER_MAX_ITERATIONS}\n")
                base_master.write(f"Set MaxControlIter={SOLVER_MAX_CONTROL_ITER}\n")
                base_master.write("Solve\n")
                base_master.write(f"redirect {OpenDSSFileTypes.COORDINATE_FILE.value}\n")

        # base_master.write(f"BusCoords {filename}\n")

    def _write_substation_master(self, substations_redirect):
        for substation in substations_redirect:
            if (Path(substation) / OpenDSSFileTypes.MASTER_FILE.value).is_file():
                with open(
                    Path(substation) / OpenDSSFileTypes.MASTER_FILE.value, "a"
                ) as substation_master:
                    # TODO: provide ordering so LineCodes before Lines
                    for dss_file in substations_redirect[substation]:
                        if (Path(substation).parent / dss_file).exists():
                            substation_master.write("redirect " + str(dss_file))
                            substation_master.write("\n")

    def _write_feeder_master(self, feeders_redirect):
        for feeder in feeders_redirect:
            if (Path(feeder) / OpenDSSFileTypes.MASTER_FILE.value).is_file():
                with open(Path(feeder) / OpenDSSFileTypes.MASTER_FILE.value, "a") as feeder_master:
                    # TODO: provide ordering so LineCodes before Lines
                    for dss_file in feeders_redirect[feeder]:
                        if (Path(feeder).parent / dss_file).exists():
                            feeder_master.write("redirect " + str(dss_file))
                            feeder_master.write("\n")
