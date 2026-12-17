from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from gdm.distribution.equipment.solar_equipment import SolarEquipment
from gdm.distribution.equipment.battery_equipment import BatteryEquipment
from gdm.distribution.equipment.inverter_equipment import InverterEquipment
from gdm.distribution.enums import VoltageTypes
from gdm.quantities import ActivePower, ApparentPower, EnergyDC, Voltage
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class SolarEquipmentMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Equipment"
    cyme_section = "ELECTRONIC CONVERTER GENERATOR"

    def parse(self, row, converter_row=None, dg_row=None):
        name = row["ID"]
        kvll = float(row["KVLL"])

        # Prefer CONVERTER for inverter KVA; fall back to equipment KVA
        if converter_row is not None and converter_row.get("ConverterRating") not in (None, ""):
            kva = float(converter_row["ConverterRating"])
            efficiency = float(converter_row.get("Efficiency", 100.0))
        else:
            kva = float(row["KVA"])
            efficiency = 100.0

        # Prefer DGGENERATIONMODEL for active power; fall back to equipment value
        if dg_row is not None and dg_row.get("ActiveGeneration") not in (None, ""):
            active_kw = float(dg_row["ActiveGeneration"])
        else:
            active_kw = float(row["ActiveGeneration"])

        solar_equipment = SolarEquipment(
            name=name,
            rated_power=ActivePower(active_kw, "kilowatt"),
            power_temp_curve=None,
            resistance=50.0,
            reactance=0.0,
            rated_voltage=Voltage(kvll, "kilovolt"),
            voltage_type=VoltageTypes.LINE_TO_LINE,
        )

        inverter_equipment = InverterEquipment(
            name=name + "_inverter",
            rated_apparent_power=ApparentPower(kva, "kva"),
            rise_limit=None,
            fall_limit=None,
            dc_to_ac_efficiency=efficiency,
            cutout_percent=10.0,
            cutin_percent=10.0,
            eff_curve=None,
        )

        return solar_equipment, inverter_equipment


class BatteryEquipmentMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Equipment"
    cyme_section = "BESS"

    def parse(self, row, rated_voltage, voltage_type, converter_row=None):
        name = row["ID"]
        rated_energy_kwh = float(row["RatedStorageEnergy"])
        max_charge_kw = float(row["MaxChargingPower"])
        max_discharge_kw = float(row["MaxDischargingPower"])
        charge_eff = float(row["ChargeEfficiency"])
        discharge_eff = float(row["DischargeEfficiency"])
        # Absent entirely (not just blank) on an older CYME BESS export -
        # default to 0 idling loss, matching the max_power_kw<=0 fallback
        # below that already assumes idling_eff=100 when there's no data.
        idling_losses_kw = float(row.get("IdlingActiveLosses", 0) or 0)

        max_power_kw = max(max_charge_kw, max_discharge_kw)
        if max_power_kw > 0:
            idling_eff = max(0.0, 100.0 - (idling_losses_kw / max_power_kw * 100.0))
        else:
            idling_eff = 100.0

        # Prefer CONVERTER for inverter KVA and efficiency
        if converter_row is not None and converter_row.get("ConverterRating") not in (None, ""):
            inverter_kva = float(converter_row["ConverterRating"])
            efficiency = float(converter_row.get("Efficiency", 100.0))
        else:
            inverter_kva = max_power_kw
            efficiency = 100.0

        battery_equipment = BatteryEquipment(
            name=name,
            rated_energy=EnergyDC(rated_energy_kwh, "kWh"),
            rated_power=ActivePower(max_discharge_kw, "kilowatt"),
            charging_efficiency=charge_eff,
            discharging_efficiency=discharge_eff,
            idling_efficiency=idling_eff,
            rated_voltage=rated_voltage,
            voltage_type=voltage_type,
        )

        inverter_equipment = InverterEquipment(
            name=name + "_inverter",
            rated_apparent_power=ApparentPower(inverter_kva, "kva"),
            rise_limit=None,
            fall_limit=None,
            dc_to_ac_efficiency=efficiency,
            cutout_percent=10.0,
            cutin_percent=10.0,
            eff_curve=None,
        )

        return battery_equipment, inverter_equipment
