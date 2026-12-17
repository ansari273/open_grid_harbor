from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from gdm.distribution.equipment.phase_voltagesource_equipment import PhaseVoltageSourceEquipment
from gdm.quantities import Angle, Reactance, Resistance, Voltage
from gdm.distribution.enums import VoltageTypes
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem

# Maps Phase enum value ("A"/"B"/"C") to OperatingVoltage/Angle index (1/2/3)
_PHASE_NAME_TO_IDX: dict[str, int] = {"A": 1, "B": 2, "C": 3}


class PhaseVoltageSourceEquipmentMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    def parse(
        self,
        bus,
        nominal_kv_ll: float,
        operating_voltages: dict,
        operating_angles: dict,
        r1: float = 0.001,
        x1: float = 0.001,
        r0: float = 0.001,
        x0: float = 0.001,
    ):
        """Create one PhaseVoltageSourceEquipment per phase using per-phase ASCII data.

        Parameters
        ----------
        bus              : DistributionBus — provides phase list
        nominal_kv_ll    : nominal L-L base kV from [SOURCE EQUIVALENT] Voltage field
        operating_voltages: {1: kv_ln_A, 2: kv_ln_B, 3: kv_ln_C} from OperatingVoltage1/2/3
        operating_angles : {1: deg_A, 2: deg_B, 3: deg_C} from OperatingAngle1/2/3
        r1, x1, r0, x0  : sequence impedances in ohms
        """
        sources = []
        phases = list(bus.phases)
        num_phases = len(phases)
        default_voltage = next(iter(operating_voltages.values()), 0.001) if operating_voltages else 0.001

        for i, phase in enumerate(phases):
            # Map Phase.A/B/C to 1/2/3 to look up OperatingVoltage/Angle per phase
            phase_name = phase.value if hasattr(phase, "value") else str(phase)
            phase_idx = _PHASE_NAME_TO_IDX.get(phase_name, i + 1)

            op_voltage_kv = operating_voltages.get(phase_idx, default_voltage)
            op_angle_deg = operating_angles.get(phase_idx, i * (360.0 / max(num_phases, 1)))

            source = PhaseVoltageSourceEquipment.model_construct(
                name=f"{bus.name}-phase-source-{i + 1}",
                r0=Resistance(r0, "ohm"),
                r1=Resistance(r1, "ohm"),
                x0=Reactance(x0, "ohm"),
                x1=Reactance(x1, "ohm"),
                voltage=Voltage(op_voltage_kv, "kilovolt"),
                voltage_type=VoltageTypes.LINE_TO_GROUND,
                angle=Angle(op_angle_deg, "degree"),
            )
            sources.append(source)
        return sources
