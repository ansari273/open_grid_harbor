from abc import ABC
from uuid import uuid4

from loguru import logger

from open_grid_harbor.readers.cyme.constants import ModelUnitSystem
from gdm.distribution.enums import Phase
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.geometry_branch import GeometryBranch
from gdm.distribution.components.matrix_impedance_branch import MatrixImpedanceBranch
from gdm.distribution.equipment.geometry_branch_equipment import GeometryBranchEquipment
from gdm.distribution.equipment.matrix_impedance_branch_equipment import (
    MatrixImpedanceBranchEquipment,
)
from gdm.quantities import Distance

_GEOMETRY_PHASE_ORDER = [Phase.A, Phase.B, Phase.C]


class CymeMapper(ABC):
    def __init__(self, system, units=ModelUnitSystem):
        self.system = system
        self.units = units

    def _get_geometry_phase_labels(self, name):
        """Per-position phase label (A/B/C/N) for a GeometryBranchEquipment,
        in the same order as its conductors/horizontal_positions/
        vertical_positions lists — recorded at equipment-parse time (see
        GeometryBranchEquipmentMapper/GeometryBranchByPhaseEquipmentMapper)
        since GeometryBranchEquipment itself only stores a flat conductor
        list and loses which CYME column (cond1/cond2/cond3/neutral) each
        entry came from. Kept on `self.system` so it's naturally scoped to
        one circuit's conversion, the same lifetime as the equipment names
        themselves.
        """
        return getattr(self.system, "_geometry_phase_labels", {}).get(name)

    def _set_geometry_phase_labels(self, name, labels):
        if not hasattr(self.system, "_geometry_phase_labels"):
            self.system._geometry_phase_labels = {}
        self.system._geometry_phase_labels[name] = labels

    def _narrow_geometry_equipment_to_phases(self, equipment, phases, context_name):
        """Return a GeometryBranchEquipment specific to a branch's real phase
        count, when its (shared) CYME LINE equipment record's genuine phase
        count doesn't match the branch's.

        CYME LINE equipment is a physical pole/spacing template shared by
        every section built with that hardware, independent of how many of
        its conductor positions actually carry current on a given span
        (e.g. a single-phase tap built on a 3-phase-rated cross-arm, or —
        more rarely — a delta-secondary cable whose phase count was widened
        by phase-consistency correction beyond what its single-phase-rated
        template provides for). Which position is genuinely phase A/B/C
        versus a neutral that shifted into a lower index (e.g. a
        2-position crossarm where cond3 was never populated) can't be
        inferred from list position alone, so this relies on the
        authoritative per-position labels recorded by the equipment mapper;
        if none were recorded (or the position count no longer lines up),
        no per-branch equipment is created rather than risk silently
        swapping in the wrong conductor.

        The writer derives a shared LineGeometry's NPhases by scanning every
        branch that references the equipment by name (there is no other
        place to get a single NPhases for a name-keyed OpenDSS object from),
        so any branch whose real phase count differs from the equipment's
        genuine count must get its own uniquely-named copy - otherwise its
        phase count would leak into the NPhases computed for every other,
        unrelated branch still legitimately sharing the original name.
        """
        labels = self._get_geometry_phase_labels(equipment.name)
        if labels is None or len(labels) != len(equipment.conductors):
            return equipment

        genuine_phases = [label for label in labels if label in _GEOMETRY_PHASE_ORDER]
        real_phases = [p for p in phases if p in _GEOMETRY_PHASE_ORDER]
        if len(real_phases) == len(genuine_phases):
            return equipment

        if len(real_phases) < len(genuine_phases):
            # keep whichever position(s) match the branch's real phase(s), plus any
            # neutral position(s) (label not in A/B/C), regardless of index order
            keep_indices = [i for i, label in enumerate(labels) if label in real_phases]
            keep_indices += [
                i for i, label in enumerate(labels) if label not in _GEOMETRY_PHASE_ORDER
            ]
        else:
            # The branch needs more real phases than this template has genuine phase
            # positions for (e.g. a delta-secondary cable phase-consistency-corrected
            # to 2 phases, built on hardware only physically wired for 1). There's no
            # missing conductor to recover here, so every existing position is kept
            # as-is; the branch still gets its own copy purely so its NPhases doesn't
            # bleed into the shared name used by branches that generally fit the
            # template.
            keep_indices = list(range(len(labels)))

        phase_suffix = "".join(p.value for p in real_phases) or "none"
        narrowed_name = f"{equipment.name}_{phase_suffix}"

        existing = self.system.list_components_by_name(GeometryBranchEquipment, narrowed_name)
        if existing:
            return existing[0]

        narrowed = GeometryBranchEquipment.model_construct(
            name=narrowed_name,
            conductors=[equipment.conductors[i] for i in keep_indices],
            horizontal_positions=(
                Distance(
                    [equipment.horizontal_positions.magnitude[i] for i in keep_indices],
                    equipment.horizontal_positions.units,
                )
                if equipment.horizontal_positions is not None
                else None
            ),
            vertical_positions=(
                Distance(
                    [equipment.vertical_positions.magnitude[i] for i in keep_indices],
                    equipment.vertical_positions.units,
                )
                if equipment.vertical_positions is not None
                else None
            ),
        )
        self.system.add_component(narrowed)
        self._set_geometry_phase_labels(narrowed_name, [labels[i] for i in keep_indices])

        if len(real_phases) < len(genuine_phases):
            logger.warning(
                f"Line geometry '{equipment.name}' is a {len(genuine_phases)}-phase template but "
                f"{context_name} is only connected as {phase_suffix}-phase; narrowed geometry to "
                f"'{narrowed_name}', keeping only the conductor position(s) for phase(s) "
                f"{phase_suffix}."
            )
        else:
            logger.warning(
                f"Line geometry '{equipment.name}' is only a {len(genuine_phases)}-phase "
                f"template but {context_name} requires {phase_suffix}-phase; no source "
                f"conductor position exists for the extra phase(s), so '{narrowed_name}' "
                f"reuses every existing position as a phase conductor (no neutral) - this "
                f"reflects a data gap in the source CYME model, not a normal conversion step."
            )
        return narrowed

    def _map_device_cable(self, row, cable_sections, phases, from_bus, to_bus):
        """Model the physical cable/conductor recorded on this section as a separate
        upstream Line in series with a fuse/switch/recloser, when one exists in the
        source data.

        CYME's Location field tells us which end of the section the device sits on:
        'S' = source end (device first, cable second), 'L' = load end (cable first,
        device second, the default when Location is unspecified).

        The cable can be recorded in CYME as a matrix-impedance cable
        (UNDERGROUNDLINE/OVERHEADLINEUNBALANCED SETTING) or a geometry-based overhead
        line (OVERHEADLINE/OVERHEAD BYPHASE SETTING) - the component type built differs
        accordingly, so both must be checked or the conductor silently goes unmodeled.
        """
        section_id = str(row["SectionID"])
        cable_row = cable_sections.get(section_id)
        if cable_row is None:
            return None

        if self.units == ModelUnitSystem.SI:
            length = Distance(float(cable_row["Length"]), "meter")
        else:
            length = Distance(float(cable_row["Length"]), "foot")
        if length <= 0:
            length = Distance(1e-6, "m" if self.units == ModelUnitSystem.SI else "ft")

        cyme_section = cable_row.get("cyme_section")
        is_geometry_cable = cyme_section in ("OVERHEADLINE SETTING", "OVERHEAD BYPHASE SETTING")
        # get_component raises ISNotStored on a miss rather than returning
        # None (confirmed against a real feeder: a device's upstream cable
        # referenced equipment ID "3P_250_SAL", which has no matching row in
        # Equipment.txt's [LINE] section on that export) - the `if equipment
        # is None: return None` fallback right below only works if a missing
        # lookup is turned into None here first. Same fix already applied to
        # GeometryBranchMapper.map_equipment's own equivalent lookup (see
        # components/geometry_branch.py) for the non-cable-modeling case.
        try:
            if is_geometry_cable:
                equipment_name = (
                    cable_row["LineCableID"]
                    if cyme_section == "OVERHEADLINE SETTING"
                    else cable_row["DeviceNumber"]
                )
                equipment = self.system.get_component(
                    component_type=GeometryBranchEquipment, name=equipment_name
                )
            else:
                equipment_name = f"{cable_row['LineCableID']}_{len(phases)}"
                equipment = self.system.get_component(
                    component_type=MatrixImpedanceBranchEquipment, name=equipment_name
                )
        except Exception:
            equipment = None

        if equipment is None:
            return None

        cable_name = f"{section_id}_cable"
        if is_geometry_cable:
            equipment = self._narrow_geometry_equipment_to_phases(equipment, phases, cable_name)

        intermediate_name = f"{section_id}_cable"
        try:
            intermediate_bus = self.system.get_component(
                component_type=DistributionBus, name=intermediate_name
            )
        except Exception:
            intermediate_bus = to_bus.model_copy(
                update={"name": intermediate_name, "uuid": uuid4()}
            )
            self.system.add_component(intermediate_bus)

        location = str(row.get("Location") or "").strip().upper()
        if location == "S":
            cable_buses = [intermediate_bus, to_bus]
            device_from, device_to = from_bus, intermediate_bus
        else:
            cable_buses = [from_bus, intermediate_bus]
            device_from, device_to = intermediate_bus, to_bus

        # cable_name is named distinctly from section_id/DeviceNumber: the device this
        # cable is stacked with (switch/fuse/recloser/regulator) is very often named
        # after the same SectionID, and both device and cable serialize to OpenDSS
        # "Line.<name>" objects - an identical name would collide in the shared DSS
        # Line namespace even though they're different GDM component types.
        if is_geometry_cable:
            cable_line = GeometryBranch.model_construct(
                name=cable_name,
                buses=cable_buses,
                length=length,
                phases=phases,
                equipment=equipment,
            )
        else:
            cable_line = MatrixImpedanceBranch(
                name=cable_name,
                buses=cable_buses,
                length=length,
                phases=phases,
                equipment=equipment,
            )
        return cable_line, device_from, device_to

    def _downstream_phases(self, bus_name: str, section_id_sections: dict) -> list:
        """Return the Phase enums used by sections that start at bus_name.

        Looks only at the load-side (downstream) sections — those whose FromNodeID
        equals bus_name — to determine which phases are actually carried beyond that bus.
        """
        phases = []
        for section in section_id_sections.values():
            if str(section.get("FromNodeID", "")) == bus_name:
                p_str = section.get("Phase", "")
                for char, enum in [("A", Phase.A), ("B", Phase.B), ("C", Phase.C)]:
                    if char in p_str and enum not in phases:
                        phases.append(enum)
        return phases

    def _required_phase_count(self, is_delta: bool, raw_phase_count: int) -> int:
        """Minimum number of physical phase conductors a winding must carry.

        ``raw_phase_count`` is the number of phase characters CYME recorded for
        this winding (e.g. len("AC") == 2), *before* collapsing to the
        equipment's nominal unit count. A 2-conductor delta winding (e.g.
        Phase="AC") is CYME's normal representation of a single delta *unit*
        spanning 2 line phases — nominal unit count 1 — and is already fully
        specified; it is not the same as a 2-unit open-delta *bank*, which is
        built from two separate 1-phase delta units and, as a bank, touches all
        3 line phases. A wye winding's conductor count always equals its raw
        phase count exactly.
        """
        if is_delta:
            nominal_unit_count = 1 if raw_phase_count == 2 else raw_phase_count
            return 3 if nominal_unit_count >= 2 else 2
        return raw_phase_count

    def _apply_phase_consistency(
        self,
        name: str,
        winding_label: str,
        nominal_phases: list,
        is_delta: bool,
        trace_bus_name: str,
        section_id_sections: dict,
        trace_fn,
    ) -> list:
        """Ensure a winding meets the minimum phase count for its connection type.

        If the CYME source data under-specifies a delta winding's phases (e.g. a
        1-phase delta transformer whose section only lists one conductor), trace
        the network graph via ``trace_fn`` (typically ``_downstream_phases`` off
        the winding's own bus) to recover the missing phase(s) from the phases
        actually wired elsewhere on the same node. Every phase added this way is
        logged as a warning, since it reflects a data issue in the original CYME
        model, not a normal conversion step.
        """
        required = self._required_phase_count(is_delta, len(nominal_phases))
        phases = list(nominal_phases)
        if len(phases) >= required:
            return phases

        traced = trace_fn(trace_bus_name, section_id_sections)
        for p in traced:
            if len(phases) >= required:
                break
            if p not in phases:
                phases.append(p)
                logger.warning(
                    f"Phase consistency: transformer {name} {winding_label} winding is "
                    f"{'delta' if is_delta else 'wye'} with only "
                    f"{[x.value for x in nominal_phases]} defined in the source CYME data "
                    f"(requires >= {required} for this connection/phase-count combination); "
                    f"assigned phase {p.value} found on conductors at bus {trace_bus_name}."
                )

        if len(phases) < required:
            logger.warning(
                f"Phase consistency: transformer {name} {winding_label} winding still has "
                f"only {[x.value for x in phases]} after tracing bus {trace_bus_name} — "
                f"expected >= {required} phases for a "
                f"{'delta' if is_delta else 'wye'} winding. Source CYME data may be incomplete."
            )
        return phases
