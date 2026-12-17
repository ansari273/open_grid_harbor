from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from open_grid_harbor.readers.cyme.equipment.load_equipment import LoadEquipmentMapper
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_load import DistributionLoad
from gdm.distribution.enums import Phase
from loguru import logger
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class DistributionLoadMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Load"
    cyme_section = "CUSTOMER LOADS"

    def parse(self, row, section_id_sections, equipment_file, load_record):
        name = self.map_name(row)

        bus = self.map_bus(row, section_id_sections)
        phases = self.map_phases(row)
        equipment = self.map_equipment(row, equipment_file)
        if equipment is None:
            return None

        if load_record.get(name) is not None:
            # Combines powers from multiple customer IDs to their spot loads.
            # Individual customer loads are not supported.

            existing_load = load_record.get(name)
            existing_load.equipment.phase_loads[0].real_power += equipment.phase_loads[
                0
            ].real_power
            existing_load.equipment.phase_loads[0].reactive_power += equipment.phase_loads[
                0
            ].reactive_power
            return None

        if len(phases) == 0:
            logger.warning(f"Load {name} has no phase values. Skipping...")
            return None

        load = DistributionLoad.model_construct(
            name=name, bus=bus, phases=phases, equipment=equipment
        )
        load_record[name] = load
        return load

    def map_name(self, row):
        load_phase = row["LoadPhase"]
        return row["DeviceNumber"] + "_" + str(load_phase)

    def map_bus(self, row, section_id_sections):
        # CYME models loads at the end (downstream/secondary side) of the section they're
        # attached to, not the start. Prefer the section's to-bus so loads land on the same
        # bus CYME shows them on; fall back to the from-bus only if the to-bus is missing.
        section_id = row["SectionID"]
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]

        # get_component raises ISNotStored on a miss rather than returning
        # None - same fix as geometry_branch.py's map_equipment/cyme_mapper.
        # py's _map_device_cable, needed here for the "no bus" fallback
        # below to actually trigger on a dangling FromNodeID/ToNodeID
        # instead of crashing the whole conversion.
        try:
            to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)
        except Exception:
            to_bus = None

        try:
            from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        except Exception:
            from_bus = None

        if to_bus is None:
            if from_bus is None:
                logger.warning(f"Load {section_id} has no bus")
                return None
            return from_bus
        return to_bus

    def map_phases(self, row):
        phases = []
        if row["LoadPhase"] is not None:
            phase = row["LoadPhase"]
            if phase == "A":
                phases.append(Phase.A)
            elif phase == "B":
                phases.append(Phase.B)
            elif phase == "C":
                phases.append(Phase.C)
            elif phase == "ABC":
                phases.extend([Phase.A, Phase.B, Phase.C])
            elif phase == "AB":
                phases.extend([Phase.A, Phase.B])
            elif phase == "BC":
                phases.extend([Phase.B, Phase.C])
            elif phase == "CA":
                phases.extend([Phase.C, Phase.A])
        return phases

    def map_equipment(self, row, equipment_file):
        # LoadModelID from CUSTOMER LOADS references the [LOAD MODEL INFORMATION]
        # section in Load.txt, which only defines ID and Name (e.g. 1 → DEFAULT).
        # No ZIP coefficients or model type are stored there, so it carries no
        # electrical definition.  The actual load behaviour (ZIP coefficients) is
        # derived from CustomerType via PhaseLoadEquipmentMapper.ZIP_MAP.
        mapper = LoadEquipmentMapper(self.system)
        equipment_row = equipment_file.loc[row["DeviceNumber"]]
        if equipment_row is not None:
            equipment = mapper.parse(equipment_row, row)
            return equipment

        return None
