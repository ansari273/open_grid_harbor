from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_capacitor import DistributionCapacitor
from gdm.distribution.controllers.distribution_capacitor_controller import (
    VoltageCapacitorController,
)
from gdm.distribution.enums import ConnectionType, Phase, VoltageTypes
from gdm.quantities import ReactivePower, Voltage
from gdm.distribution.equipment.phase_capacitor_equipment import PhaseCapacitorEquipment
from gdm.distribution.equipment.capacitor_equipment import CapacitorEquipment
from loguru import logger
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem
from open_grid_harbor.constants import LL_LN_CONVERSION_FACTOR
from open_grid_harbor.conversion_warnings import record_ambiguous_capacitor_control

# Standard base voltage for OpenDSS CapControl PTRatio computation (120 V sensing side)
_CAP_CTRL_SENSING_VOLTS = 120.0


class DistributionCapacitorMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "SHUNT CAPACITOR SETTING"

    # Appended to a controller name when it must be written to OpenDSS but
    # disabled. Mirrors DistributionRegulatorMapper._INACTIVE_MARKER -
    # write.py's _REG_CTRL_INACTIVE strips this substring from the rendered
    # DSS name and appends " Enabled=No" to that controller's line.
    _INACTIVE_MARKER = "_DISABLED"

    def parse(self, row, section_id_sections):
        name = self.map_name(row)
        bus = self.map_bus(row, section_id_sections)
        phases = self.map_phases(row, section_id_sections)
        controllers = self.map_controllers(row)
        equipment = self.map_equipment(row, phases)
        in_service = self.map_in_service(row)
        return DistributionCapacitor.model_construct(
            name=name,
            bus=bus,
            phases=phases,
            controllers=controllers,
            equipment=equipment,
            in_service=in_service,
        )

    def map_name(self, row):
        return row["DeviceNumber"]

    def map_phases(self, row, section_id_sections):
        phases = []

        # Check which phases have non-zero kvar values. `.get(..., 0.0)`
        # alone only covers a MISSING column; an older CYME export can have
        # the column present but blank for a given row, which `.get()`
        # faithfully returns as `""`. Route through `_safe_float` (already
        # used elsewhere in this file, e.g. `_phase_kvar_map_from_row`) so a
        # blank value is treated as 0 instead of raising.
        if ("FixedKVARA" in row and self._safe_float(row.get("FixedKVARA", 0.0)) > 0) or (
            "SwitchedKVARA" in row and self._safe_float(row.get("SwitchedKVARA", 0.0)) > 0
        ):
            phases.append(Phase.A)
        if ("FixedKVARB" in row and self._safe_float(row.get("FixedKVARB", 0.0)) > 0) or (
            "SwitchedKVARB" in row and self._safe_float(row.get("SwitchedKVARB", 0.0)) > 0
        ):
            phases.append(Phase.B)
        if ("FixedKVARC" in row and self._safe_float(row.get("FixedKVARC", 0.0)) > 0) or (
            "SwitchedKVARC" in row and self._safe_float(row.get("SwitchedKVARC", 0.0)) > 0
        ):
            phases.append(Phase.C)

        # Some CYME datasets (e.g. 13-node sample) encode capacitor phase in
        # the `Phase` column and kvar in aggregate `KVAR`/`ThreePhaseKVAR`.
        # Fall back to section phase parsing when per-phase kvar columns are
        # not present or all zero.
        if phases == []:
            phase_text = str(row.get("Phase", "")).strip().upper()
            phase_map = {"A": Phase.A, "B": Phase.B, "C": Phase.C}
            phases = [phase_map[ch] for ch in ("A", "B", "C") if ch in phase_text]

        # A delta-connected bank ties two phase conductors directly
        # together - unlike a wye/grounded bank, it can never legitimately
        # be single-phase. CYME sometimes reports a 2-phase (e.g. A-C)
        # delta bank's entire rating under just one of its two connected
        # phases' kvar column (observed on a real feeder: capacitor
        # DEV1001, Connection=D on an "AC"-phased section, with
        # FixedKVARA=0 but FixedKVARC=50) - trusting the kvar columns alone
        # there under-detects the phase count, which downstream
        # (writers/opendss/components/distribution_capacitor.py's
        # single-node Bus1 for a 1-phase device) writes a bus spec with
        # only one terminal, which OpenDSS silently treats as wye despite
        # Conn=delta. Cross-check against the section's own phase
        # designation and widen to it whenever the kvar columns found
        # fewer than 2 phases for a delta bank.
        connection = str(row.get("Connection", "")).strip().upper()
        if connection in ("D", "DELTA") and len(phases) < 2:
            section = section_id_sections.get(row["SectionID"])
            section_phase_text = str((section or {}).get("Phase", "")).strip().upper()
            phase_map = {"A": Phase.A, "B": Phase.B, "C": Phase.C}
            section_phases = [phase_map[ch] for ch in ("A", "B", "C") if ch in section_phase_text]
            if len(section_phases) >= 2:
                phases = section_phases

        if phases == []:
            raise ValueError(
                f"Could not determine phases for capacitor {row['DeviceNumber']} on section {row['SectionID']} - no phases have kvar > 0"
            )
        return phases

    def map_bus(self, row, section_id_sections):
        section_id = row["SectionID"]
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]
        to_bus = None
        from_bus = None

        # get_component raises ISNotStored on a miss rather than returning
        # None - same fix as geometry_branch.py's map_equipment/cyme_mapper.
        # py's _map_device_cable, needed here for the "no bus" fallback
        # below to actually trigger on a dangling FromNodeID/ToNodeID
        # instead of crashing the whole conversion.
        try:
            from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        except Exception:
            from_bus = None

        try:
            to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)
        except Exception:
            to_bus = None

        if from_bus is None:
            if to_bus is None:
                logger.warning(f"Capacitor {section_id} has no bus")
                return None
            return to_bus
        return from_bus

    def _compute_pt_ratio(self, row):
        """Compute OpenDSS CapControl PTRatio from the capacitor's rated voltage.

        CYME's [SHUNT CAPACITOR SETTING] has no explicit PT field (unlike
        [REGULATOR SETTING], which has CT/PT columns), so PTRatio is derived
        from KV the same way DistributionRegulatorMapper._compute_pt_ratio
        does: for delta-connected banks KV is line-to-line, so LN = KV /
        sqrt(3); for wye-connected banks KV is already line-to-neutral.
        """
        kv = self._safe_float(row.get("KV", 0.0))
        if kv <= 0:
            return 1.0
        connection = row.get("Connection", "Y")
        kv_ln = kv / LL_LN_CONVERSION_FACTOR if connection in ("D", "DELTA") else kv
        return kv_ln * 1000.0 / _CAP_CTRL_SENSING_VOLTS

    def map_controllers(self, row):
        """Build a voltage CapControl from the CYME [SHUNT CAPACITOR SETTING] row.

        CYME stores a single control record per capacitor device (not per
        phase), so one VoltageCapacitorController represents the whole bank
        when Control indicates an active voltage controller. Control=0 or
        blank means a fixed (uncontrolled) bank - no controller is created.
        """
        control = str(row.get("Control", "")).strip()
        if control != "1":
            return []

        on_voltage = self._safe_float(row.get("OnValueA", row.get("ONSetting", 0.0)))
        off_voltage = self._safe_float(row.get("OffValueA", row.get("OFFSetting", 0.0)))
        if on_voltage <= 0 or off_voltage <= 0:
            logger.warning(
                f"Capacitor {row['DeviceNumber']} has Control=1 but no valid on/off "
                "voltage settings. Skipping controller."
            )
            return []

        ctrl_name = f"{row['DeviceNumber']}_ctrl"

        # ControllingPhase=0 (or blank) means CYME didn't pin the controller
        # to a specific sensing phase. Still emit the CapControl so the
        # setpoints are visible in the output, but disable it rather than
        # guess which phase it should monitor.
        controlling_phase = str(row.get("ControllingPhase", "")).strip()
        if controlling_phase in ("0", ""):
            reason = (
                "ControllingPhase is not set to a specific phase "
                f"({row.get('ControllingPhase', '')!r}); controller written but disabled"
            )
            logger.warning(f"Capacitor {row['DeviceNumber']}: {reason}")
            record_ambiguous_capacitor_control(row["DeviceNumber"], reason)
            ctrl_name += self._INACTIVE_MARKER

        return [
            VoltageCapacitorController.model_construct(
                name=ctrl_name,
                on_voltage=Voltage(on_voltage, "volt"),
                off_voltage=Voltage(off_voltage, "volt"),
                pt_ratio=self._compute_pt_ratio(row),
            )
        ]

    def _map_voltage_type(self, row):
        connection = row.get("Connection", "Y")
        if connection in ("Y", "YNG"):
            return VoltageTypes.LINE_TO_GROUND
        return VoltageTypes.LINE_TO_LINE

    def _map_connection_type(self, row):
        """CapacitorEquipment.connection_type defaults to ConnectionType.STAR
        (see gdm.distribution.equipment.capacitor_equipment) and nothing set
        it from CYME's own Connection field until now - every CYME
        capacitor, delta or not, was silently written out with Conn=wye
        (writers/opendss/components/distribution_capacitor.py's
        self.connection_map[equipment.connection_type]), the actual cause
        behind a "delta capacitor modeled as Y" report even after the
        phase-count fix above (map_phases) already fixed the other half of
        that same symptom (a mis-phased single-node Bus1 that OpenDSS would
        also silently treat as wye regardless of a correct Conn=delta).
        Same "D"/"DELTA" vs. everything-else convention _compute_pt_ratio
        already uses for this same Connection field.
        """
        connection = str(row.get("Connection", "")).strip().upper()
        if connection in ("D", "DELTA"):
            return ConnectionType.DELTA
        return ConnectionType.STAR

    def _safe_float(self, value, default=0.0):
        try:
            if value is None or value == "":
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    def _phase_kvar_map_from_row(self, row):
        return {
            Phase.A: self._safe_float(row.get("FixedKVARA", 0.0))
            + self._safe_float(row.get("SwitchedKVARA", 0.0)),
            Phase.B: self._safe_float(row.get("FixedKVARB", 0.0))
            + self._safe_float(row.get("SwitchedKVARB", 0.0)),
            Phase.C: self._safe_float(row.get("FixedKVARC", 0.0))
            + self._safe_float(row.get("SwitchedKVARC", 0.0)),
        }

    def _apply_aggregate_kvar_fallback(self, row, phases, phase_kvar_map):
        if any(value > 0 for value in phase_kvar_map.values()) or len(phases) == 0:
            return phase_kvar_map

        three_phase_kvar = self._safe_float(row.get("ThreePhaseKVAR", 0.0))
        kvar = self._safe_float(row.get("KVAR", 0.0))
        if three_phase_kvar > 0:
            per_phase_kvar = three_phase_kvar / len(phases)
        elif kvar > 0:
            # CYME SHUNT CAPACITOR SETTING commonly stores per-phase
            # kvar in KVAR for multi-phase rows (e.g. Phase=ABC).
            per_phase_kvar = kvar
        else:
            per_phase_kvar = 0.0

        if per_phase_kvar > 0:
            for phase in phases:
                phase_kvar_map[phase] = per_phase_kvar
        return phase_kvar_map

    def _is_initially_closed(self, row):
        """Whether this capacitor bank is presently connected, from CYME's
        own CurrentClosedPhase field (SHUNT CAPACITOR SETTING) — the bank's
        actual, currently-observed switching state, not InitiallyClosedPhase
        (its as-designed/nameplate default). A snapshot power flow should
        start from what CYME says the bank is doing right now, not what it
        was originally built to do — e.g. on a real feeder, capacitor
        DEV1002 has InitiallyClosedPhase=7 (all phases, i.e. designed
        to be closed) but CurrentClosedPhase=0 (presently open), while a
        neighboring bank DEV1003 has CurrentClosedPhase=7 (presently
        connected).

        CurrentClosedPhase is a per-phase bitmask in CYME's own export (0 =
        no phase closed, up to 7 = all three) — every value observed across
        every available CYME dataset is either 0 or 7, never a partial
        value in between. That's fortunate, because this driver's own
        Capacitor object already always combines every phase into one
        multi-phase OpenDSS object (see writers/opendss/components/
        distribution_capacitor.py's map_bus) with a single shared States=
        array, so there would be no way to represent a genuinely mixed
        per-phase state here regardless of the bitmask's exact per-bit
        encoding — only whether ANY phase is closed (bank in service) vs.
        none are (bank fully open) is actually representable, which is
        exactly the 0-vs-nonzero check below.

        Blank/missing (e.g. a Control-less fixed capacitor, which has no
        switching state to track at all — CurrentClosedPhase is only ever
        populated for Control=1 voltage-controlled banks in every dataset
        seen) defaults to closed/connected, matching a fixed bank's own
        always-on nature.
        """
        raw = row.get("CurrentClosedPhase")
        if raw is None or str(raw).strip() == "":
            return True
        try:
            return int(float(raw)) != 0
        except (TypeError, ValueError):
            return True

    def _build_phase_capacitors(self, row, phases, phase_kvar_map):
        phase_capacitors = []
        num_banks_on = 1 if self._is_initially_closed(row) else 0
        for phase in phases:
            kvar_value = phase_kvar_map[phase]
            if kvar_value <= 0:
                continue
            phase_capacitor = PhaseCapacitorEquipment(
                name=self._phase_name(row, phase),
                rated_reactive_power=ReactivePower(kvar_value, "kilovar"),
                num_banks_on=num_banks_on,
            )
            phase_capacitors.append(phase_capacitor)
        return phase_capacitors

    def map_equipment(self, row, phases):
        """Map equipment using actual phase-specific kvar values from Network row.

        Instead of reading generic equipment template from Equipment.txt,
        read the actual installed phase-specific values from SHUNT CAPACITOR SETTING.
        """
        rated_voltage = Voltage(self._safe_float(row.get("KV", 0.0)), "kilovolt")
        voltage_type = self._map_voltage_type(row)
        connection_type = self._map_connection_type(row)
        phase_kvar_map = self._phase_kvar_map_from_row(row)
        phase_kvar_map = self._apply_aggregate_kvar_fallback(row, phases, phase_kvar_map)
        phase_capacitors = self._build_phase_capacitors(row, phases, phase_kvar_map)

        equipment = CapacitorEquipment(
            name=row["DeviceNumber"],
            phase_capacitors=phase_capacitors,
            connection_type=connection_type,
            rated_voltage=rated_voltage,
            voltage_type=voltage_type,
        )
        return equipment

    def _phase_name(self, row, phase):
        """Generate phase-specific name for phase capacitor."""
        base_name = row["DeviceNumber"]
        if phase == Phase.A:
            return base_name + "_A"
        elif phase == Phase.B:
            return base_name + "_B"
        elif phase == Phase.C:
            return base_name + "_C"
        return base_name

    def map_in_service(self, row):
        return int(self._safe_float(row.get("ConnectionStatus", 0.0))) == 0
