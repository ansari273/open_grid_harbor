from gdm.distribution.controllers import RegulatorController
from gdm.distribution import DistributionSystem

from open_grid_harbor.writers.opendss.opendss_mapper import OpenDSSMapper
from open_grid_harbor.writers.opendss.components.distribution_regulator import (
    DELTA_PHASE_PAIR_TERMINALS,
)
from open_grid_harbor.enumerations import OpenDSSFileTypes


class RegulatorControllerMapper(OpenDSSMapper):
    altdss_name = "RegControl"
    # altdss_composition_name = "RegControl"
    altdss_composition_name = None
    opendss_file = OpenDSSFileTypes.REGULATOR_CONTROLLERS_FILE.value

    def __init__(self, model: RegulatorController, xfmr_name: str, system: DistributionSystem):
        super().__init__(model, system)
        self.model: RegulatorController = model
        self.xfmr_name = xfmr_name

    def map_name(self):
        self.opendss_dict["Name"] = self.get_opendss_safe_name(self.model.name)
        self.opendss_dict["Transformer"] = self.get_opendss_safe_name(self.xfmr_name)
        # Winding=2 / TapWinding=2: regulate and tap the secondary winding by default.
        self.opendss_dict["Winding"] = 2
        self.opendss_dict["TapWinding"] = 2

    def map_delay(self):
        # Standard OpenDSS defaults: 15 s initial delay, 2 s per subsequent tap change.
        self.opendss_dict["Delay"] = 15
        self.opendss_dict["TapDelay"] = 2

    def map_v_setpoint(self):
        self.opendss_dict["VReg"] = self.model.v_setpoint.to("volts").magnitude

    def map_min_v_limit(self):
        self.opendss_dict["VMinLimit"] = self.model.min_v_limit.to("volts").magnitude

    def map_max_v_limit(self):
        self.opendss_dict["VMaxLimit"] = self.model.max_v_limit.to("volts").magnitude

    def map_pt_ratio(self):
        self.opendss_dict["PTRatio"] = self.model.pt_ratio

    def map_use_ldc(self):
        ...

    def map_is_reversible(self):
        self.opendss_dict["Reversible"] = self.model.is_reversible

    def map_ldc_R(self):
        self.opendss_dict["R"] = self.model.ldc_R.to("volts").magnitude

    def map_ldc_X(self):
        self.opendss_dict["X"] = self.model.ldc_X.to("volts").magnitude

    def map_ct_primary(self):
        self.opendss_dict["CTPrim"] = self.model.ct_primary.to("ampere").magnitude

    def map_max_step(self):
        self.opendss_dict["MaxTapChange"] = self.model.max_step

    def map_bandwidth(self):
        self.opendss_dict["Band"] = self.model.bandwidth.to("volts").magnitude

    def map_controlled_bus(self):
        bus = self.model.controlled_bus
        phase = self.model.controlled_phase
        # A regulated bus that's itself delta-connected (see the CYME
        # reader's map_equipment — a delta regulator's secondary now mirrors
        # its primary, in-line on a single phase pair) needs a phase-to-phase
        # sensing bus, e.g. Bus=2009.1.2, not a single line-to-neutral
        # node — a single-node Bus= on a delta bus leaves the RegControl
        # sensing an undefined/artifact voltage rather than the real
        # regulated leg. Same terminal pairing the Transformer object itself
        # uses for this winding (DistributionRegulatorMapper.map_buses).
        if bus.voltage_type == "line-to-line":
            phase_str = getattr(phase, "value", str(phase))
            dss_phases = DELTA_PHASE_PAIR_TERMINALS.get(phase_str, self.phase_map[phase])
        else:
            dss_phases = self.phase_map[phase]
        self.opendss_dict["Bus"] = f"{self.get_opendss_safe_name(bus.name)}{dss_phases}"

    def map_controlled_phase(self):
        ...
