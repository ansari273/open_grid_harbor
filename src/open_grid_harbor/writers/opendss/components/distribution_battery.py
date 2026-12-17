from gdm.distribution.components import DistributionBattery
from gdm.distribution import DistributionSystem

from open_grid_harbor.writers.opendss.opendss_mapper import OpenDSSMapper
from open_grid_harbor.enumerations import OpenDSSFileTypes
from open_grid_harbor.constants import LL_LN_CONVERSION_FACTOR, GENERATOR_VMINPU, GENERATOR_VMAXPU


class DistributionBatteryMapper(OpenDSSMapper):
    def __init__(self, model: DistributionBattery, system: DistributionSystem):
        super().__init__(model, system)

    altdss_name = "Storage_kWRatedkvar"
    altdss_composition_name = "Storage"
    opendss_file = OpenDSSFileTypes.STORAGE_FILE.value

    def map_in_service(self):
        self.opendss_dict["Enabled"] = self.model.in_service

    def map_name(self):
        self.opendss_dict["Name"] = self.get_opendss_safe_name(self.model.name)

        profile_name = self.get_profile_name(self.model)
        if profile_name:
            self.opendss_dict["Yearly"] = profile_name

    def map_bus(self):
        num_phases = len(self.model.phases)
        self.opendss_dict["Bus1"] = self.get_opendss_safe_name(self.model.bus.name)
        for phase in self.model.phases:
            self.opendss_dict["Bus1"] += self.phase_map[phase]
        nom_voltage = self.model.bus.rated_voltage.to("kV").magnitude
        voltage_type = self.model.bus.voltage_type
        # Normalize to L-N (delta-secondary buses store rated_voltage as L-L)
        if voltage_type == "line-to-line":
            nom_voltage = nom_voltage / LL_LN_CONVERSION_FACTOR
        # Single-phase wye → L-N; delta (2-phase) or 3-phase → L-L
        if num_phases == 1:
            self.opendss_dict["kV"] = nom_voltage
        else:
            self.opendss_dict["kV"] = nom_voltage * LL_LN_CONVERSION_FACTOR

    def map_phases(self):
        # 2-phase = delta (line-to-line) single-phase device in OpenDSS
        if len(self.model.phases) == 2:
            self.opendss_dict["Phases"] = 1
        else:
            self.opendss_dict["Phases"] = len(self.model.phases)

    def map_active_power(self):
        ...

    def map_reactive_power(self):
        self.opendss_dict["kvar"] = self.model.reactive_power.to("kilovar").magnitude

    def map_controller(self):
        ...

    def map_inverter(self):
        inverter = self.model.inverter
        self.opendss_dict["kVA"] = inverter.rated_apparent_power.to("kilova").magnitude
        self.opendss_dict["pctCutIn"] = inverter.cutin_percent
        self.opendss_dict["pctCutOut"] = inverter.cutout_percent
        self.opendss_dict["VMinpu"] = GENERATOR_VMINPU
        self.opendss_dict["VMaxpu"] = GENERATOR_VMAXPU

    def map_equipment(self):
        equipment = self.model.equipment
        self.opendss_dict["kWRated"] = equipment.rated_power.to("kilowatt").magnitude
        self.opendss_dict["kWhRated"] = equipment.rated_energy.to("kWh").magnitude
        self.opendss_dict["kWhStored"] = equipment.rated_energy.to("kWh").magnitude * 0.5
        self.opendss_dict["pctEffCharge"] = equipment.charging_efficiency
        self.opendss_dict["pctEffDischarge"] = equipment.discharging_efficiency
        self.opendss_dict["pctIdlingkW"] = 100.0 - equipment.idling_efficiency
