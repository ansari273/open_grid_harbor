import math

from loguru import logger

from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from open_grid_harbor.readers.cyme.equipment.generator_equipment import (
    BatteryEquipmentMapper,
    SolarEquipmentMapper,
)
from gdm.distribution.components.distribution_battery import DistributionBattery
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_solar import DistributionSolar
from gdm.distribution.enums import Phase
from gdm.quantities import ActivePower, Irradiance, ReactivePower
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem

_PHASE_TEXT_MAP = {
    "A": [Phase.A],
    "B": [Phase.B],
    "C": [Phase.C],
    "AB": [Phase.A, Phase.B],
    "BA": [Phase.B, Phase.A],
    "BC": [Phase.B, Phase.C],
    "CB": [Phase.C, Phase.B],
    "CA": [Phase.C, Phase.A],
    "AC": [Phase.A, Phase.C],
    "ABC": [Phase.A, Phase.B, Phase.C],
    # Numeric CYME phase codes
    "1": [Phase.A],
    "2": [Phase.B],
    "3": [Phase.C],
    "4": [Phase.A, Phase.B],
    "5": [Phase.B, Phase.C],
    "6": [Phase.C, Phase.A],
    "0": [Phase.A, Phase.B, Phase.C],
}


def _parse_phases(phase_val):
    key = str(phase_val).strip().upper()
    phases = _PHASE_TEXT_MAP.get(key)
    if phases is None:
        logger.warning(f"Unrecognized CYME phase value '{phase_val}'; defaulting to ABC.")
        phases = [Phase.A, Phase.B, Phase.C]
    return phases


def _get_equipment_id(row):
    for col in ("EqID", "EquipmentId", "EquipmentID"):
        if col in row.index and row[col] not in (None, ""):
            return str(row[col])
    return None


def _get_phase(row, *candidates):
    """Return the phase string from the first matching column."""
    for col in candidates:
        if col in row.index and row[col] not in (None, ""):
            return str(row[col])
    return "ABC"


def _map_bus(system, row, section_id_sections, device_label):
    section_id = str(row["SectionID"])
    section = section_id_sections.get(section_id)
    if section is None:
        logger.warning(f"{device_label} section {section_id} not found in section map.")
        return None
    from_bus = system.get_component(DistributionBus, name=section["FromNodeID"])
    if from_bus is not None:
        return from_bus
    to_bus = system.get_component(DistributionBus, name=section["ToNodeID"])
    if to_bus is None:
        logger.warning(f"{device_label} {section_id} has no valid bus.")
    return to_bus


class DistributionSolarMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    # Network file: [ELECTRONIC CONVERTER GENERATOR SETTING]
    # FORMAT: SectionID, Location, EqID, DeviceNumber, ..., EqPhase, ...
    #   EqID       -> Equipment.txt [ELECTRONIC CONVERTER GENERATOR].ID
    #   DeviceNumber -> Network.txt [CONVERTER].DeviceNumber  (inverter kVA, efficiency)
    #   DeviceNumber -> Network.txt [DGGENERATIONMODEL].DeviceNumber (active power, PF)
    cyme_file = "Network"
    cyme_section = "ELECTRONIC CONVERTER GENERATOR SETTING"

    def parse(self, row, section_id_sections, equipment_data, converter_data, dg_data):
        device_number = str(row["DeviceNumber"])

        bus = _map_bus(self.system, row, section_id_sections, "Solar")
        if bus is None:
            return None

        eq_id = _get_equipment_id(row)
        if eq_id is None:
            logger.warning(f"Solar device {device_number} has no EqID; skipping.")
            return None

        equipment_row = equipment_data.get(eq_id)
        if equipment_row is None:
            logger.warning(
                f"Solar equipment '{eq_id}' not found in equipment file; skipping {device_number}."
            )
            return None

        converter_row = converter_data.get(device_number)
        dg_row = dg_data.get(device_number)

        eq_mapper = SolarEquipmentMapper(self.system, units=self.units)
        solar_equipment, inverter_equipment = eq_mapper.parse(
            equipment_row, converter_row=converter_row, dg_row=dg_row
        )

        # Use section Phase as primary source: EqPhase can be a single letter (e.g. 'B')
        # for a delta device that actually spans two conductors (e.g. BC on a BC section).
        section_id = str(row["SectionID"])
        section = section_id_sections.get(section_id, {})
        phase_str = (section.get("Phase") or "") if section else ""
        if not phase_str:
            phase_str = _get_phase(row, "EqPhase", "Phase")
        phases = _parse_phases(phase_str)

        # Active power: prefer DGGENERATIONMODEL (per-device dispatch), fall back to equipment
        if dg_row is not None and dg_row.get("ActiveGeneration") not in (None, ""):
            active_kw = float(dg_row["ActiveGeneration"])
            pf_pct = float(dg_row.get("PowerFactor", 100.0))
        else:
            active_kw = float(equipment_row["ActiveGeneration"])
            pf_pct = float(equipment_row["PF"])

        pf = max(0.0, min(1.0, abs(pf_pct) / 100.0))
        reactive_kvar = active_kw * math.tan(math.acos(pf)) if pf < 1.0 else 0.0

        return DistributionSolar.model_construct(
            name=device_number,
            bus=bus,
            phases=phases,
            equipment=solar_equipment,
            inverter=inverter_equipment,
            controller=None,
            active_power=ActivePower(active_kw, "kilowatt"),
            reactive_power=ReactivePower(reactive_kvar, "kilovar"),
            irradiance=Irradiance(1000.0, "watt/m^2"),
        )


class DistributionBatteryMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    # Network file: [BESS SETTINGS]
    # FORMAT: SectionID, Location, DeviceNumber, ..., EquipmentID, Phase, ...
    # NOTE: CYME file uses FORMAT_BESSSETTING (no trailing S) despite [BESS SETTINGS] header
    #   EquipmentID  -> Equipment.txt [BESS].ID  (energy/power ratings)
    #   DeviceNumber -> Network.txt [CONVERTER].DeviceNumber  (inverter kVA, efficiency)
    cyme_file = "Network"
    cyme_section = "BESS SETTINGS"

    def parse(self, row, section_id_sections, equipment_data, converter_data):
        device_number = str(row["DeviceNumber"])

        bus = _map_bus(self.system, row, section_id_sections, "Battery")
        if bus is None:
            return None

        eq_id = _get_equipment_id(row)
        if eq_id is None:
            logger.warning(f"Battery device {device_number} has no EquipmentID; skipping.")
            return None

        equipment_row = equipment_data.get(eq_id)
        if equipment_row is None:
            logger.warning(
                f"Battery equipment '{eq_id}' not found in equipment file; skipping {device_number}."
            )
            return None

        converter_row = converter_data.get(device_number)

        eq_mapper = BatteryEquipmentMapper(self.system, units=self.units)
        battery_equipment, inverter_equipment = eq_mapper.parse(
            equipment_row,
            rated_voltage=bus.rated_voltage,
            voltage_type=bus.voltage_type,
            converter_row=converter_row,
        )

        # Use section Phase as primary source (same logic as solar: EqPhase may understate
        # the connection for delta devices on multi-phase sections).
        section_id = str(row["SectionID"])
        section = section_id_sections.get(section_id, {})
        phase_str = (section.get("Phase") or "") if section else ""
        if not phase_str:
            phase_str = _get_phase(row, "Phase", "EqPhase")
        phases = _parse_phases(phase_str)

        return DistributionBattery.model_construct(
            name=device_number,
            bus=bus,
            phases=phases,
            equipment=battery_equipment,
            inverter=inverter_equipment,
            controller=None,
            active_power=ActivePower(0.0, "kilowatt"),
            reactive_power=ReactivePower(0.0, "kilovar"),
        )
