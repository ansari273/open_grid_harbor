from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from open_grid_harbor.readers.cyme.equipment.matrix_impedance_switch_equipment import (
    MatrixImpedanceSwitchEquipment,
)
from gdm.distribution.components.matrix_impedance_switch import MatrixImpedanceSwitch
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.enums import Phase
from open_grid_harbor.readers.cyme.constants import DEFAULT_BRANCH_LENGTH
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class MatrixImpedanceSwitchMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "SWITCH SETTING"

    def parse(self, row, used_sections, section_id_sections, cable_sections):
        name = self.map_name(row)
        section_id = str(row["SectionID"])
        from_bus, to_bus = self.map_buses(row, section_id_sections)
        phases = self.map_phases(row, section_id_sections, to_bus)
        is_closed = self.map_is_closed(row, phases)
        equipment = self.map_equipment(row, phases)

        components = []
        device_from, device_to = from_bus, to_bus
        cable = self._map_device_cable(row, cable_sections, phases, from_bus, to_bus)
        if cable is not None:
            cable_line, device_from, device_to = cable
            components.append(cable_line)

        used_sections.add(section_id)
        switch = MatrixImpedanceSwitch(
            name=name,
            buses=[device_from, device_to],
            length=self.map_length(row),
            phases=phases,
            is_closed=is_closed,
            equipment=equipment,
        )
        components.append(switch)
        return components

    def map_name(self, row):
        device_number = str(row.get("DeviceNumber") or "").strip()
        if device_number:
            return device_number
        return row["SectionID"]

    def map_buses(self, row, section_id_sections):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]

        from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)
        return from_bus, to_bus

    def map_length(self, row):
        length = DEFAULT_BRANCH_LENGTH
        return length

    def map_phases(self, row, section_id_sections, to_bus):
        # Use the downstream bus's phases so the switch carries every phase required by
        # equipment connected beyond it, not just the phase(s) recorded on this section alone.
        if to_bus is not None and to_bus.phases:
            return list(to_bus.phases)

        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        phase = section["Phase"]
        phases = []
        if "A" in phase:
            phases.append(Phase.A)
        if "B" in phase:
            phases.append(Phase.B)
        if "C" in phase:
            phases.append(Phase.C)
        return phases

    def map_is_closed(self, row, phases):
        # NStatus is constant (always "0") across every switch in CYME exports and does
        # not encode open/closed state. ClosedPhase is the actual per-phase indicator:
        # e.g. "ABC" (fully closed), "B" (only phase B closed), "NONE" (fully open).
        closed_phase_str = str(row.get("ClosedPhase") or "").strip().upper()
        return [phase.value in closed_phase_str for phase in phases]

    def map_equipment(self, row, phases):
        switch_id = f"{row['EqID']}_{len(phases)}"
        switch = self.system.get_component(
            component_type=MatrixImpedanceSwitchEquipment, name=switch_id
        )
        return switch
