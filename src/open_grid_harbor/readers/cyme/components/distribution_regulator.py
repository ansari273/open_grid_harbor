from loguru import logger
from infrasys.quantities import Time

from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from gdm.distribution.common.sequence_pair import SequencePair
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_regulator import DistributionRegulator
from gdm.distribution.controllers.distribution_regulator_controller import RegulatorController
from gdm.distribution.equipment.distribution_transformer_equipment import (
    DistributionTransformerEquipment,
    WindingEquipment,
)
from gdm.distribution.enums import ConnectionType, Phase, VoltageTypes
from gdm.quantities import ApparentPower, Current, Voltage
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem
from open_grid_harbor.conversion_warnings import record_disabled_regulator_phase

# Standard base voltage for OpenDSS RegControl PTRatio computation (120 V sensing side)
_REG_CTRL_SENSING_VOLTS = 120.0


def _safe_float(value, default):
    """float(value), falling back to `default` for anything that isn't a
    genuine number - a missing key (row.get's own default already handles
    that), a blank string, or the literal text "None" some CYME exports
    write out for a truly absent numeric field instead of leaving the cell
    empty (observed directly: Rset/Xset et al. on a real regulator export,
    where plain `row.get(key, default) or default` doesn't catch it since
    the non-empty string "None" is truthy).
    """
    if value is None or value == "" or value == "None":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

# CYME's own regulator data has no series-impedance field at all — this
# driver previously hardcoded a near-ideal 0.001% for both %R and X12,
# which is fine for a single regulator in an otherwise radial path (the
# rest of the feeder's real impedance still limits current), but breaks
# down as soon as multiple regulator windings end up in any kind of loop
# with each other (e.g. three single-phase delta in-line regulators
# closing a ring, or two regulator stages in series) — verified directly:
# with near-zero impedance, any small mismatch between windings (a tap
# adjustment, a control that hasn't converged to the same point as its
# neighbors) drives a large circulating current and the loop's voltage
# collapses instead of settling. These values instead match a typical
# real single-phase step-voltage regulator's nameplate impedance (small,
# but not negligible — regulators are deliberately low-impedance, just
# not zero) and were confirmed to resolve the collapse in that same
# testing while still solving cleanly for a normal, non-looped regulator.
_REGULATOR_PCT_RESISTANCE = 0.3
_REGULATOR_PCT_REACTANCE = 1.2


class DistributionRegulatorMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "REGULATOR SETTING"

    def parse(
        self,
        row,
        used_sections,
        section_id_sections,
        equipment_data,
        physical_line_sections=None,
        bus_config_map=None,
    ):
        base_name = self.map_name(row)
        section_id = str(row["SectionID"])
        section = section_id_sections.get(section_id)
        if section is None:
            logger.warning(f"Section {section_id} not found for regulator {base_name}. Skipping")
            return None

        equipment_row = equipment_data.get(row["EqID"], None)

        # All phases in the section determine the transformer model (one per phase).
        all_phases = self.map_section_phases(section)
        if not all_phases:
            logger.warning(f"No phases found for regulator {base_name}. Skipping")
            return None

        # Active phases (PhaseON) determine which phases get a RegulatorController.
        # Fall back to all section phases when PhaseON is not specified.
        active_phases = self.map_active_phases(row) or all_phases

        buses = self.map_buses(section)
        primary_bus_name = str(section.get("FromNodeID", ""))
        primary_conn = self.map_primary_connection_type(primary_bus_name, row, bus_config_map)

        # This section may also carry a physical cable/conductor (e.g. an
        # OVERHEADLINE SETTING row on the same SectionID). All phase windings
        # share the section's real endpoints, so the cable is modeled once,
        # ahead of the per-phase loop, and every winding routes through the
        # resulting intermediate bus rather than straight to the real bus.
        cable_line = None
        if physical_line_sections is not None:
            cable = self._map_device_cable(row, physical_line_sections, all_phases, buses[0], buses[1])
            if cable is not None:
                cable_line, device_from, device_to = cable
                buses = [device_from, device_to]

        regulators = []
        for phase in all_phases:
            phase_suffix = self.map_phase_suffix(phase)
            phase_name = f"{base_name}_{phase_suffix}"
            single_phase = [phase]
            winding_phases = [single_phase, single_phase]
            phase_buses = list(buses)
            equipment = self.map_equipment(row, equipment_row, single_phase, phase_buses, phase_name, primary_conn)
            controllers = self.map_controllers(
                row, equipment_row, single_phase, phase_buses[1], phase_name,
                is_active=(phase in active_phases), primary_conn=primary_conn,
            )
            try:
                regulator = DistributionRegulator.model_construct(
                    name=phase_name,
                    buses=phase_buses,
                    winding_phases=winding_phases,
                    equipment=equipment,
                    controllers=controllers,
                )
                regulators.append(regulator)
            except Exception as e:
                logger.warning(f"Failed to create DistributionRegulator {phase_name}: {e}")

        if regulators:
            used_sections.add(section_id)
            if cable_line is not None:
                regulators.append(cable_line)
        return regulators if regulators else None

    def map_name(self, row):
        device_number = str(row.get("DeviceNumber") or "").strip()
        if device_number:
            return device_number
        return row["SectionID"]

    def map_buses(self, section):
        from_bus = self.system.get_component(
            component_type=DistributionBus,
            name=section["FromNodeID"],
        )
        to_bus = self.system.get_component(
            component_type=DistributionBus,
            name=section["ToNodeID"],
        )
        return [from_bus, to_bus]

    def map_section_phases(self, section):
        """All phases present in the section — used to build one transformer per phase."""
        phase_str = str(section.get("Phase") or "")
        phases = []
        if "A" in phase_str:
            phases.append(Phase.A)
        if "B" in phase_str:
            phases.append(Phase.B)
        if "C" in phase_str:
            phases.append(Phase.C)
        return phases

    def map_active_phases(self, row):
        """Phases listed in PhaseON — only these phases receive a RegulatorController."""
        phase_str = str(row.get("PhaseON") or "")
        phases = []
        if "A" in phase_str:
            phases.append(Phase.A)
        if "B" in phase_str:
            phases.append(Phase.B)
        if "C" in phase_str:
            phases.append(Phase.C)
        return phases

    def map_equipment(self, row, equipment_row, phases, buses, regulator_name, primary_conn):
        total_taps = int(_safe_float((equipment_row or {}).get("Taps", 32), 32))
        max_buck = _safe_float(row.get("MaxBuck", (equipment_row or {}).get("MaxBuck", 10)), 10)
        max_boost = _safe_float(row.get("MaxBoost", (equipment_row or {}).get("MaxBoost", 10)), 10)
        nameplate_kva = _safe_float((equipment_row or {}).get("KVA", 100), 100)

        # A step-voltage regulator's nameplate kVA rates only its series
        # (boost) winding, not the full line-through power it actually
        # carries — OpenDSS has no native "regulator" object, so the
        # Transformer this becomes needs its kVAs= set to the equivalent
        # line capacity, not the nameplate value, or every downstream
        # capacity figure (e.g. powerflow_results.csv's max_rating_amps)
        # understates it by roughly 1/max_boost. Standard formula: line kVA
        # = nameplate kVA / (max boost as a fraction) — e.g. 167 kVA at a
        # 10% boost rating -> 1670 kVA equivalent transformer.
        if max_boost > 0:
            kva = nameplate_kva / (max_boost / 100)
        else:
            kva = nameplate_kva
            logger.warning(
                f"Regulator {regulator_name}: MaxBoost is 0 — using nameplate KVA "
                f"({nameplate_kva}) as the equivalent transformer capacity, unscaled"
            )

        # Secondary always mirrors the primary's connection type — a delta
        # regulator on a delta system is physically an in-line series device
        # (both terminals on the same phase pair, e.g. bus1.1.2 -> bus2.1.2),
        # not a delta-primary/wye-secondary isolation transformer. The old
        # hardcoded STAR secondary forced a wye reconstruction step
        # somewhere downstream of every delta regulator, and — confirmed
        # directly against a real feeder — left the regulated leg's actual
        # line-to-line voltage undefined by the transformer itself, which
        # OpenDSS then silently resolved as if the bank were wye. Keeping
        # both windings the same connection type keeps the system delta
        # the whole way through and needs no reconstruction transformer.
        secondary_conn = primary_conn

        kv_ln = _safe_float((equipment_row or {}).get("KVLN", 0), 0)
        if kv_ln > 0:
            if primary_conn == ConnectionType.DELTA:
                # CYME KVLN stores VLL for a delta regulator — both windings
                # see the same line-to-line voltage now that the secondary
                # is delta too (see secondary_conn above), so no LL->LN
                # conversion is needed on either side.
                primary_voltage = Voltage(kv_ln, "kilovolt")
                primary_voltage_type = VoltageTypes.LINE_TO_LINE
                secondary_voltage = Voltage(kv_ln, "kilovolt")
                secondary_voltage_type = VoltageTypes.LINE_TO_LINE
            else:
                # CYME KVLN stores VLN for wye-primary regulators.
                primary_voltage = Voltage(kv_ln, "kilovolt")
                primary_voltage_type = VoltageTypes.LINE_TO_GROUND
                secondary_voltage = Voltage(kv_ln, "kilovolt")
                secondary_voltage_type = VoltageTypes.LINE_TO_GROUND
        else:
            # Fallback to bus voltages when equipment data is absent.
            primary_voltage = buses[0].rated_voltage
            primary_voltage_type = (
                buses[0].voltage_type if buses[0].voltage_type else VoltageTypes.LINE_TO_LINE
            )
            secondary_voltage = buses[1].rated_voltage
            secondary_voltage_type = (
                buses[1].voltage_type if buses[1].voltage_type else VoltageTypes.LINE_TO_LINE
            )

        # The primary (source-side) winding has no physical tap changer of
        # its own — only the secondary winding is ever adjusted, via
        # TapWinding=2 on the RegControl (see map_controllers below and
        # writers/opendss/controllers/distribution_regulator_controller.py).
        # It must stay pinned at true neutral (1.0), not CYME's current
        # TapA/TapB/TapC position: that position already describes where the
        # secondary winding sits relative to a fixed 1.0 primary, so writing
        # it onto the primary too — verified directly against a real feeder
        # regulator that CYME had left mid-range (tap +12 of ±16) — cancels
        # out the boost/buck the regulator has actually already applied in
        # the field, and permanently locks the solver's usable range to a
        # sliver near whichever bound (MinTap/MaxTap, both absolute) that
        # starting position happened to be closest to.
        primary_taps = [1.0 for _ in phases]
        secondary_taps = [
            self.map_tap_position(row, phase, total_taps, max_buck, max_boost) for phase in phases
        ]

        min_tap_pu = 1 - max_buck / 100
        max_tap_pu = 1 + max_boost / 100

        windings = [
            WindingEquipment.model_construct(
                name=f"{row['SectionID']}_primary",
                resistance=_REGULATOR_PCT_RESISTANCE,
                is_grounded=primary_conn == ConnectionType.STAR,
                rated_voltage=primary_voltage,
                voltage_type=primary_voltage_type,
                rated_power=ApparentPower(kva, "kilova"),
                num_phases=len(phases),
                connection_type=primary_conn,
                tap_positions=primary_taps,
                total_taps=total_taps,
                min_tap_pu=min_tap_pu,
                max_tap_pu=max_tap_pu,
            ),
            WindingEquipment.model_construct(
                name=f"{row['SectionID']}_secondary",
                resistance=_REGULATOR_PCT_RESISTANCE,
                is_grounded=secondary_conn == ConnectionType.STAR,
                rated_voltage=secondary_voltage,
                voltage_type=secondary_voltage_type,
                rated_power=ApparentPower(kva, "kilova"),
                num_phases=len(phases),
                connection_type=secondary_conn,
                tap_positions=secondary_taps,
                total_taps=total_taps,
                min_tap_pu=min_tap_pu,
                max_tap_pu=max_tap_pu,
            ),
        ]

        return DistributionTransformerEquipment.model_construct(
            name=f"{row.get('EqID', 'REGULATOR')}_{regulator_name}",
            pct_no_load_loss=0.0,
            pct_full_load_loss=_REGULATOR_PCT_RESISTANCE,
            windings=windings,
            coupling_sequences=[SequencePair(0, 1)],
            winding_reactances=[_REGULATOR_PCT_REACTANCE],
            is_center_tapped=False,
        )

    def map_primary_connection_type(self, primary_bus_name, row, bus_config_map=None):
        if bus_config_map:
            config = bus_config_map.get(str(primary_bus_name), "Y")
            return ConnectionType.DELTA if config == "D" else ConnectionType.STAR
        # Fallback: use Lagging field when no graph config is available.
        lagging = int(_safe_float(row.get("Lagging", 0), 0))
        return ConnectionType.DELTA if lagging == 1 else ConnectionType.STAR

    def map_tap_position(self, row, phase, total_taps, max_buck, max_boost):
        suffix = self.map_phase_suffix(phase)
        raw_tap = _safe_float(row.get(f"Tap{suffix}", 0), 0)

        # CYME regulator taps are positions around neutral (0). Convert to pu.
        half_taps = max(total_taps / 2, 1)
        step_up = (max_boost / 100) / half_taps
        step_down = (max_buck / 100) / half_taps
        if raw_tap >= 0:
            return 1 + raw_tap * step_up
        return 1 + raw_tap * step_down

    # Marker appended to controller name for phases not in PhaseON.
    # write.py strips this and appends Enabled=No to the RegControl DSS line.
    _INACTIVE_MARKER = "_DISABLED"

    def _compute_pt_ratio(self, row, equipment_row):
        """Compute OpenDSS PTRatio from the secondary winding's own sensing voltage.

        The secondary always has the same connection type as the primary
        (see map_equipment) — Y-Y regulators sense line-to-neutral and CYME's
        KVLN is already VLN; D-D regulators now sense line-to-line (the
        RegControl's Bus= references a phase pair, e.g. bus.1.2 — see
        map_controllers/writers/opendss/controllers/distribution_regulator_controller.py)
        and KVLN is already VLL for those. Either way PTRatio =
        secondary_sensing_volts / 120, no LL<->LN conversion needed — this
        also happens to land on the exact same value CYME's own PT field
        already carries for a delta regulator (e.g. DEV1004: KVLN=4.8kV,
        4800/120=40, matching that row's PT=40.0 exactly), a solid
        cross-check that this is the sensing convention CYME itself intends.
        """
        kv_ln = _safe_float((equipment_row or {}).get("KVLN", 0), 0)
        if kv_ln <= 0:
            return _safe_float(row.get("PT", (equipment_row or {}).get("PT", 1)), 1)
        return kv_ln * 1000.0 / _REG_CTRL_SENSING_VOLTS

    def map_controllers(
        self, row, equipment_row, phases, controlled_bus, regulator_name, is_active=True,
        primary_conn=None,
    ):
        max_step = int(max(_safe_float(row.get("MaxBuck", 0), 0), _safe_float(row.get("MaxBoost", 0), 0)))
        pt_ratio = self._compute_pt_ratio(row, equipment_row)
        ct_primary = _safe_float(row.get("CT", (equipment_row or {}).get("CT", 0)), 0)
        is_reversible = bool(
            int(_safe_float(row.get("Reversible", (equipment_row or {}).get("Reversible", 0)), 0))
        )

        controllers = []
        for phase in phases:
            suffix = self.map_phase_suffix(phase)
            v_setpoint = _safe_float(row.get(f"Vset{suffix}", row.get("VsetA", 120)), 120)
            bandwidth = _safe_float(row.get(f"BandWidth{suffix}", row.get("BandWidthA", 2)), 2)
            ldc_r = _safe_float(row.get(f"Rset{suffix}", 0), 0)
            ldc_x = _safe_float(row.get(f"Xset{suffix}", 0), 0)
            use_ldc = abs(ldc_r) > 0 or abs(ldc_x) > 0

            ctrl_name = f"{regulator_name}_{suffix}"
            if not is_active:
                ctrl_name += self._INACTIVE_MARKER
                # A delta regulator's inactive phase gets no RegControl at
                # all in the OpenDSS output — write.py's
                # _expand_delta_regulator_autotransformer models it as a
                # plain bypass Reactor instead, since it was never a
                # series-impedance device to begin with (see there). Only a
                # wye regulator's inactive phase still gets an actual
                # disabled RegControl line (writers/opendss/write.py's
                # _REG_CTRL_INACTIVE handling).
                if primary_conn == ConnectionType.DELTA:
                    reason = (
                        f"phase {phase.value} is not in CYME PhaseON for this regulator; "
                        "modeled as a plain bypass connection, no RegControl written"
                    )
                else:
                    reason = (
                        f"phase {phase.value} is not in CYME PhaseON for this regulator; "
                        "controller written but disabled"
                    )
                logger.warning(f"Regulator {regulator_name}: {reason}")
                record_disabled_regulator_phase(regulator_name, reason)

            controllers.append(
                RegulatorController.model_construct(
                    name=ctrl_name,
                    delay=Time(0, "seconds"),
                    v_setpoint=Voltage(v_setpoint, "volt"),
                    min_v_limit=Voltage(v_setpoint - bandwidth / 2, "volt"),
                    max_v_limit=Voltage(v_setpoint + bandwidth / 2, "volt"),
                    pt_ratio=pt_ratio,
                    use_ldc=use_ldc,
                    is_reversible=is_reversible,
                    ldc_R=Voltage(ldc_r, "volt"),
                    ldc_X=Voltage(ldc_x, "volt"),
                    ct_primary=Current(max(ct_primary, 0.0), "ampere"),
                    max_step=max_step,
                    bandwidth=Voltage(bandwidth, "volt"),
                    controlled_bus=controlled_bus,
                    controlled_phase=phase,
                )
            )

        return controllers

    def map_phase_suffix(self, phase):
        if phase == Phase.A:
            return "A"
        if phase == Phase.B:
            return "B"
        if phase == Phase.C:
            return "C"
        return "A"
