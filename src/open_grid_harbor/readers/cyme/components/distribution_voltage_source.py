from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from open_grid_harbor.readers.cyme.equipment.phase_voltagesource_equipment import (
    PhaseVoltageSourceEquipmentMapper,
)
from open_grid_harbor.constants import LL_LN_CONVERSION_FACTOR
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_vsource import DistributionVoltageSource
from gdm.distribution.equipment.voltagesource_equipment import VoltageSourceEquipment
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem
from loguru import logger


class DistributionVoltageSourceMapper(CymeMapper):
    def __init__(self, cyme_model, units=ModelUnitSystem):
        super().__init__(cyme_model, units=units)

    cyme_file = "Network"
    cyme_section = "SOURCE EQUIVALENT"

    def parse(self, row):
        name = self.map_name(row)
        bus = self.map_bus(row)
        feeder = bus.feeder
        substation = bus.substation

        # Nominal L-L base kV from CYME [SOURCE EQUIVALENT] Voltage field.
        # This is the rated system voltage (e.g. 13.2 kV), NOT the operating voltage.
        # It drives BasekV in the OpenDSS Vsource element.
        try:
            nominal_kv_ll = float(row["Voltage"]) if "Voltage" in row else 0.0
        except (ValueError, TypeError):
            nominal_kv_ll = 0.0

        # Per-phase operating voltages (L-N kV) — OperatingVoltage1/2/3
        operating_voltages: dict[int, float] = {}
        for i in range(1, 4):
            v_key = f"OperatingVoltage{i}"
            try:
                if v_key in row:
                    operating_voltages[i] = float(row[v_key])
            except (ValueError, TypeError):
                pass

        # Per-phase angles (degrees) — OperatingAngle1/2/3
        operating_angles: dict[int, float] = {}
        for i in range(1, 4):
            a_key = f"OperatingAngle{i}"
            try:
                if a_key in row:
                    operating_angles[i] = float(row[a_key])
            except (ValueError, TypeError):
                pass

        # Fallback: DesiredVoltage is a single L-L value; convert to per-phase L-N
        if not operating_voltages:
            if "DesiredVoltage" in row:
                try:
                    dv = float(row["DesiredVoltage"])
                    ln = dv / LL_LN_CONVERSION_FACTOR
                    operating_voltages = {1: ln, 2: ln, 3: ln}
                except (ValueError, TypeError):
                    pass

        if not operating_voltages:
            raise ValueError(f"Operating voltage not found in row: {row}")

        # Default angles if not present: uniform distribution
        if not operating_angles:
            num_phases = len(bus.phases)
            step = 360.0 / max(num_phases, 1)
            operating_angles = {i: (i - 1) * step for i in range(1, num_phases + 1)}

        r1, x1, r0, x0 = self._extract_impedance(row)
        phases = [phs for phs in bus.phases]
        equipment = self.map_equipment(
            bus, nominal_kv_ll, operating_voltages, operating_angles, r1, x1, r0, x0
        )

        return DistributionVoltageSource.model_construct(
            name=name,
            feeder=feeder,
            substation=substation,
            bus=bus,
            phases=phases,
            equipment=equipment,
        )

    def _extract_impedance(self, row):
        """Return (r1, x1, r0, x0) in ohms, handling multiple CYME column naming conventions."""
        # CYME 9.5+
        if "FirstLevelR1" in row.index:
            return (
                float(row["FirstLevelR1"]),
                float(row["FirstLevelX1"]),
                float(row["FirstLevelR0"]),
                float(row["FirstLevelX0"]),
            )
        # Older CYME (PositiveSequence* / ZeroSequence*)
        if "PositiveSequenceResistance" in row.index:
            return (
                float(row["PositiveSequenceResistance"]),
                float(row["PositiveSequenceReactance"]),
                float(row["ZeroSequenceResistance"]),
                float(row["ZeroSequenceReactance"]),
            )
        logger.warning("Source impedance columns not found; defaulting Z1=Z0=0.001 ohm")
        return 0.001, 0.001, 0.001, 0.001

    def map_name(self, row):
        name = row["NodeID"]
        return name

    def map_feeder(self, row):
        feeder = row["NetworkID"]
        return feeder

    def map_bus(self, row):
        bus_name = row["NodeID"]
        bus = self.system.get_component(DistributionBus, bus_name)
        return bus

    def map_equipment(self, bus, nominal_kv_ll, operating_voltages, operating_angles, r1, x1, r0, x0):
        mapper = PhaseVoltageSourceEquipmentMapper(self.system)
        sources = mapper.parse(
            bus, nominal_kv_ll, operating_voltages, operating_angles, r1, x1, r0, x0
        )
        # Encode nominal_kv_ll in the equipment name so reader.py _start_queue_w_voltage_sources()
        # can set bus.rated_voltage to the nominal base kV instead of the operating voltage.
        return VoltageSourceEquipment.model_construct(
            name=f"{bus.name}-source:{nominal_kv_ll:.4f}",
            sources=sources,
        )
