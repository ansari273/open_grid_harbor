from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from gdm.distribution.equipment.distribution_transformer_equipment import (
    DistributionTransformerEquipment,
)
from gdm.distribution.equipment.distribution_transformer_equipment import WindingEquipment
from gdm.quantities import ApparentPower, Voltage
from gdm.distribution.common.sequence_pair import SequencePair
from gdm.distribution.enums import ConnectionType, VoltageTypes
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class DistributionTransformerEquipmentMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Equipment"
    cyme_section = "TRANSFORMER"

    def parse(self, row, network_row, phase):
        name = self.map_name(row)
        pct_no_load_loss = self.map_pct_no_load_loss(row)
        pct_full_load_loss = self.map_pct_full_load_loss(row)
        is_center_tapped = self.map_is_center_tapped(row)
        windings = self.map_windings(row, network_row, is_center_tapped, phase)
        winding_reactances = self.map_winding_reactances(row, is_center_tapped)
        coupling_sequences = self.map_coupling(row, is_center_tapped)

        return DistributionTransformerEquipment.model_construct(
            name=name,
            pct_no_load_loss=pct_no_load_loss,
            pct_full_load_loss=pct_full_load_loss,
            windings=windings,
            winding_reactances=winding_reactances,
            is_center_tapped=is_center_tapped,
            coupling_sequences=coupling_sequences,
        )

    def map_name(self, row):
        name = row["ID"]
        return name

    def map_pct_no_load_loss(self, row):
        # NoLoadLosses is a testing-derived value that can be blank (not
        # just missing) even where the column exists - unlike the core
        # nameplate rating fields (KVA/KVLLprim/KVLLsec/Z1/XR) which CYME
        # always populates for a transformer to be modeled at all.
        no_load_loss = float(row["NoLoadLosses"] or 0)
        kva = float(row["KVA"])
        pct_no_load_loss = no_load_loss / kva * 100
        return pct_no_load_loss

    def map_pct_full_load_loss(self, row):
        # Need to compute rated current and rated resistance to compute full load loss
        rated_current_sec = float(row["KVA"]) * 1000 / (float(row["KVLLsec"]) * 1000)
        resistance_pu = float(row["Z1"]) / 100 / ((1 + float(row["XR"]) ** 2) ** 0.5)
        resistance_sec = resistance_pu * (float(row["KVLLsec"]) ** 2 * 1000) / float(row["KVA"])

        full_load_loss = rated_current_sec**2 * resistance_sec
        pct_full_load_loss = 100 * full_load_loss / (float(row["KVA"]) * 1000)
        return pct_full_load_loss

    def map_winding_reactances(self, row, is_center_tapped):
        xr_ratio = float(row["XR"])
        if xr_ratio == 0:
            xr_ratio = 0.01
        rx_ratio = 1 / xr_ratio
        reactance_pu = float(row["Z1"]) / 100 / ((1 + rx_ratio**2) ** 0.5)
        if is_center_tapped:
            winding_reactances = [reactance_pu * 100, reactance_pu * 100, reactance_pu * 100]
        else:
            winding_reactances = [reactance_pu * 100]
        return winding_reactances

    def map_is_center_tapped(self, row):
        # TODO Center tapped/Split phase not supported
        # This will assign it properly but handling of buses needs to be developed
        # transformer_type = row["Type"]
        # if transformer_type == '4':
        #    return True

        return False

    def map_windings(self, row, network_row, is_center_tapped, phase):
        windings = []

        winding_mapper1 = WindingEquipmentMapper(self.system)
        winding_1 = winding_mapper1.parse(row, network_row, winding_number=1, phase=phase)

        # A single-phase delta primary spans 2 section conductors (e.g. Phase="AC").
        # The secondary is still 1-phase, so collapse the phase string to 1 char.
        secondary_phase = phase
        if winding_1.num_phases == 1 and len(phase) == 2:
            secondary_phase = phase[0]

        winding_mapper2 = WindingEquipmentMapper(self.system)
        winding_2 = winding_mapper2.parse(row, network_row, winding_number=2, phase=secondary_phase)
        windings.append(winding_1)
        windings.append(winding_2)
        if is_center_tapped:
            winding_mapper3 = WindingEquipmentMapper(self.system)
            winding_3 = winding_mapper3.parse(row, network_row, winding_number=3, phase=secondary_phase)
            windings.append(winding_3)
        return windings

    def map_coupling(self, row, is_center_tapped):
        if is_center_tapped:
            coupling = [SequencePair(0, 1), SequencePair(0, 2), SequencePair(1, 2)]
        else:
            coupling = [SequencePair(0, 1)]
        return coupling


class WindingEquipmentMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Equipment"
    cyme_section = "TRANSFORMER"

    """
    connection_map = {
        0: "Y_Y",
        1: "D_Y",
        2: "D_Y",
        3: "YNG_YNG",
        4: "D_D",
        5: "DO_DO",
        6: "YO_DO",
        7: "D_YNG",
        8: "YNG_D",
        9: "Y_YNG",
        10: "YNG_Y",
        11: "Yg_Zg",
        12: "D_Zg",
    }
    """

    # The documentation is confusing on where the below connection types are used
    # It appears they are used in the equipment file although it is reported in the network file
    # Including the above map incase this is incorrect but the below map appears to be correct based on testing with CYME data
    # When Conn=99 ("Equip_Connection"), the actual connection is encoded in PhaseShiftType.
    # Mapping confirmed from CYME equipment data: PhaseShiftType=2 matches explicit D_Yg entries,
    # PhaseShiftType=11 matches Conn=7 (D_Y) entries.
    phase_shift_conn_map = {
        "0": "Yg_Yg",
        "1": "D_Yg",
        "2": "D_Yg",
        "11": "D_Y",
    }

    connection_map = {
        0: "Yg_Yg",
        1: "D_Yg",
        2: "D_D",
        3: "Y_Y",
        4: "DO_DO",
        5: "YO_D",
        6: "Yg_D",
        7: "D_Y",
        8: "Y_D",
        9: "Yg_Y",
        10: "Y_Yg",
        11: "Yg_Zg",
        12: "D_Zg",
        13: "Zg_Yg",
        14: "Zg_D",
        15: "Yg_CT",
        16: "D_CT",
        17: "Yg_DCT",
        18: "D_DCT",
        19: "Y_DCT",
        20: "DO_DOCT",
        21: "YO_DOCT",
        22: "DO_YO",
        23: "Yg_Dn",
        24: "Y_Dn",
        25: "D_Dn",
        26: "Zg_Dn",
        27: "Dn_Yg",
        28: "Dn_Y",
        29: "Dn_D",
        30: "Dn_Dn",
        31: "Dn_Zg",
        99: "Equip_Connection",
    }

    def _get_winding_type(self, row, winding, network_row=None):
        """Resolve the CYME winding connection type string, handling Conn=99.

        CYME encodes connection strings in Primary_Secondary order (e.g. "D_Y" means
        primary=D, secondary=Y). winding=0 is primary (index 0), winding=1 is secondary (index 1).

        When equipment Conn=99 ("Equip_Connection"), the network row's Conn is the authoritative
        source. PhaseShiftType is used only as a fallback when no network Conn is available.
        """
        connection_type = row["Conn"]
        if isinstance(connection_type, int) or (
            isinstance(connection_type, str) and connection_type.isdigit()
        ):
            conn_type_int = int(connection_type)
            if conn_type_int == 99:
                net_conn = network_row.get("Conn") if network_row is not None else None
                net_conn_str = str(net_conn).strip() if net_conn is not None else ""
                if net_conn_str.isdigit() and int(net_conn_str) != 99:
                    conn_string = self.connection_map.get(int(net_conn_str), "Y_Y")
                else:
                    phase_shift = str(row.get("PhaseShiftType", "0")).split(".")[0]
                    conn_string = self.phase_shift_conn_map.get(phase_shift, "Yg_Yg")
            else:
                conn_string = self.connection_map.get(conn_type_int, "Y_Y")
            return conn_string.split("_")[winding]
        return str(connection_type)

    def parse(self, row, network_row, winding_number, phase):
        name = self.map_name(row)
        resistance = self.map_resistance(row, winding_number)
        is_grounded = self.map_is_grounded(row, winding_number, network_row)
        connection_type = self.map_connection_type(row, winding_number, network_row)
        num_phases = self.map_num_phases(phase, connection_type)
        rated_voltage = self.map_rated_voltage(row, winding_number, phase, connection_type)
        voltage_type = self.map_voltage_type(phase, connection_type)
        rated_power = self.map_rated_power(row, num_phases)
        tap_positions = self.map_tap_positions(row, winding_number, network_row, phase)
        total_taps = self.map_total_taps(row)
        min_tap_pu = self.min_tap_pu(row)
        max_tap_pu = self.max_tap_pu(row)
        return WindingEquipment.model_construct(
            name=name,
            resistance=resistance,
            is_grounded=is_grounded,
            rated_voltage=rated_voltage,
            voltage_type=voltage_type,
            rated_power=rated_power,
            num_phases=num_phases,
            connection_type=connection_type,
            tap_positions=tap_positions,
            total_taps=total_taps,
            min_tap_pu=min_tap_pu,
            max_tap_pu=max_tap_pu,
        )

    def map_name(self, row):
        name = row["ID"]
        return name

    def map_resistance(self, row, winding_number):
        xr_ratio = float(row["XR"])
        resistance_pu = float(row["Z1"]) / 100 / ((1 + xr_ratio**2) ** 0.5)
        return resistance_pu * 100

    def map_is_grounded(self, row, winding_number, network_row=None):
        winding = 0 if winding_number == 1 else 1
        winding_type = self._get_winding_type(row, winding, network_row)

        if "YNG" in winding_type or "D" in winding_type or "YO" in winding_type:
            return False
        return True

    def map_rated_voltage(self, row, winding_number, phase, connection_type):
        if winding_number == 1:
            kv = float(row["KVLLprim"])
        elif winding_number == 2:
            kv = float(row["KVLLsec"])
        elif winding_number == 3:
            kv = float(row["KVLLsec"])

        # CYME stores KVLLprim/KVLLsec as line-to-line values.
        # Single-phase Y windings operate at line-to-neutral voltage.
        if len(phase) == 1 and connection_type != ConnectionType.DELTA:
            kv = kv / (3 ** 0.5)

        return Voltage(kv, "kilovolt")

    def map_voltage_type(self, phase, connection_type):
        # 3-phase transformers and all delta connections use line-to-line voltage.
        # Single-phase Y-connected windings use line-to-neutral (line-to-ground) voltage.
        if len(phase) == 1 and connection_type != ConnectionType.DELTA:
            return VoltageTypes.LINE_TO_GROUND
        return VoltageTypes.LINE_TO_LINE

    def map_rated_power(self, row, num_phases):
        # CYME's TRANSFORMER equipment records store the per-phase (single-unit)
        # KVA rating of the equipment template, e.g. a 3-phase bank of 167 kVA/phase
        # units is one 167 kVA equipment row referenced 3 times. Total rated
        # capacity is that per-phase rating times the number of phases actually in
        # service (e.g. 3 x 167 kVA = 501 kVA).
        power = float(row["KVA"]) * num_phases
        power = ApparentPower(power, "kilova")
        return power

    def map_num_phases(self, phase, connection_type=None):
        # A single-phase delta unit spans 2 conductors on the bus but is still 1-phase equipment
        if len(phase) == 2 and connection_type == ConnectionType.DELTA:
            return 1
        return len(phase)

    def map_connection_type(self, row, winding_number, network_row=None):
        winding = 0 if winding_number == 1 else 1
        winding_type = self._get_winding_type(row, winding, network_row)

        winding_connection_map = {
            "YO": "OPEN_STAR",
            "DO": "OPEN_DELTA",
            "DCT": "DELTA",
            "CT": "STAR",
        }

        if winding_type in winding_connection_map:
            connection_type = winding_connection_map[winding_type]
        elif "Z" in winding_type:
            connection_type = "ZIG_ZAG"
        elif "Y" in winding_type:
            connection_type = "STAR"
        elif "D" in winding_type:
            connection_type = "DELTA"
        else:
            connection_type = "STAR"

        return ConnectionType(connection_type)

    def map_tap_positions(self, row, winding_number, network_row, phase):
        num_phases = len(phase)

        tap_positions = []
        if winding_number == 1:
            if network_row is None:
                tap = 1.0
            else:
                tap = network_row.get("PrimTap", None)
                if tap is None:
                    tap = network_row.get("PrimaryTapSettingA", 100)
                tap = float(tap) / 100

        elif winding_number == 2 or winding_number == 3:
            if network_row is None:
                tap = 1.0
            else:
                tap = network_row.get("SecTap", None)
                if tap is None:
                    tap = network_row.get("SecondaryTapSettingA", 100)
                tap = float(tap) / 100

        # .get() (not row[...]) for Taps/MinReg_Range/MaxReg_Range below —
        # same reasoning as network_row.get(...) just above: absent entirely
        # on an older CYME export's much shorter FORMAT_TRANSFORMER (no
        # regulator-specific columns at all), not just blank on a present
        # column, and the existing ""/None fallback each already had covers
        # a missing key too (.get() with no default returns None), so this
        # is a pure crash fix — no change to the already-correct fallback
        # values for a genuinely non-regulator transformer.
        if row.get("Taps", "") == "" or row.get("Taps") is None:
            tap = 1.0
        for phase in range(1, num_phases + 1):
            tap_positions.append(tap)
        return tap_positions

    def map_total_taps(self, row):
        taps = row.get("Taps")
        if taps == "" or taps is None:
            taps = 32
        total_taps = int(taps)
        return total_taps

    def min_tap_pu(self, row):
        min_tap_pu = row.get("MinReg_Range")
        if min_tap_pu == "" or min_tap_pu is None:
            return 0.9
        min_tap_pu = 1 - float(min_tap_pu) / 100
        return float(min_tap_pu)

    def max_tap_pu(self, row):
        max_tap_pu = row.get("MaxReg_Range")
        if max_tap_pu == "" or max_tap_pu is None:
            return 1.1
        max_tap_pu = 1 + float(max_tap_pu) / 100
        return float(max_tap_pu)
