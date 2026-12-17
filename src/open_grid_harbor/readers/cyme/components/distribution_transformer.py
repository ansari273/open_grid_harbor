from uuid import uuid4
from loguru import logger
from open_grid_harbor.readers.cyme.cyme_mapper import CymeMapper
from open_grid_harbor.readers.cyme.equipment.distribution_transformer_equipment import (
    DistributionTransformerEquipmentMapper,
)
from open_grid_harbor.readers.cyme.equipment.distribution_transformer_three_winding_equipment import (
    DistributionTransformerThreeWindingEquipmentMapper,
)
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components.distribution_transformer import DistributionTransformer
from gdm.distribution.components.geometry_branch import GeometryBranch
from gdm.distribution.components.matrix_impedance_branch import MatrixImpedanceBranch
from gdm.distribution.equipment.geometry_branch_equipment import GeometryBranchEquipment
from gdm.distribution.equipment.matrix_impedance_branch_equipment import (
    MatrixImpedanceBranchEquipment,
)
from gdm.distribution.enums import ConnectionType, Phase
from gdm.quantities import Distance
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class DistributionTransformerMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "TRANSFORMER SETTING"

    def parse(self, row, used_sections, section_id_sections, equipment_data, physical_line_sections=None):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        phase = section["Phase"]

        equipment_row = equipment_data.get(row["EqID"], None)
        name = self.map_name(row)
        from_bus, to_bus = self.map_endpoint_buses(row, section_id_sections)
        winding_phases = self.map_winding_phases(row, section_id_sections, equipment_row, phase, name)
        equipment = self.map_equipment(row, equipment_row, phase)

        components = []
        buses = [from_bus, to_bus]
        # If another device (switch/fuse/recloser/etc.) already claimed this SectionID, it has
        # already modeled any conductor stacked on it — don't create a second, duplicate Line.
        cable = None
        if section_id not in used_sections:
            cable = self.map_stacked_cable(
                row, section_id, winding_phases, physical_line_sections, from_bus, to_bus
            )
        if cable is not None:
            cable_line, xfmr_from, xfmr_to = cable
            components.append(cable_line)
            buses = [xfmr_from, xfmr_to]
        elif section_id in used_sections:
            # That other device already occupies one end of this section via its own shared
            # intermediate bus (cyme_mapper._map_device_cable names it "<section_id>_cable").
            # Route the transformer through that same bus instead of the raw section endpoints,
            # or it would land in parallel with (i.e. electrically short across) that device
            # instead of in series with it.
            shared_bus = self._get_stacked_device_bus(section_id)
            if shared_bus is not None:
                location = str(row.get("Location") or "").strip().upper()
                if location == "S":
                    buses = [from_bus, shared_bus]
                else:
                    buses = [shared_bus, to_bus]

        try:
            used_sections.add(section_id)
            transformer = DistributionTransformer.model_construct(
                name=name, buses=buses, winding_phases=winding_phases, equipment=equipment
            )
            components.append(transformer)
            return components
        except Exception as e:
            logger.warning(f"Failed to create DistributionTransformer {name}: {e}")
            return components or None

    def _get_stacked_device_bus(self, section_id):
        try:
            return self.system.get_component(
                component_type=DistributionBus, name=f"{section_id}_cable"
            )
        except Exception:
            return None

    def map_name(self, row):
        device_number = str(row.get("DeviceNumber") or "").strip()
        if device_number:
            return device_number
        return f"{row['EqID']}_{row['SectionID']}"

    def map_endpoint_buses(self, row, section_id_sections):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]

        from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)
        return from_bus, to_bus

    def map_stacked_cable(self, row, section_id, winding_phases, physical_line_sections, from_bus, to_bus):
        """Model a conductor stacked on the same section as this transformer as a separate Line.

        CYME's TRANSFORMER SETTING record only carries a FromNodeID — there is no secondary
        node field. Normally the section's ToNodeID stands in for the transformer's secondary
        terminal. But when the same SectionID also carries a physical conductor row (line
        settings), that ToNodeID is actually the far end of the conductor, not the
        transformer's own secondary — CYME leaves the transformer's true secondary node
        undefined and auto-generates one next to the primary. Reproduce that here: synthesize
        the missing secondary bus and model the remaining conductor length as its own Line
        between that bus and the section's real downstream node.

        'Location' marks which end of the section the transformer sits on: 'S' = source end
        (transformer first, cable second, the default — the cable is on the secondary side),
        'L' = load end (cable first, on the primary side). The cable must carry the same
        (phase-consistency-corrected) phases as whichever winding it's electrically in series
        with, not the section's raw Phase field, or a phase recovered onto the transformer's
        winding (e.g. via downstream tracing) would be stranded on the synthetic bus instead
        of reaching the real downstream network.
        """
        if not physical_line_sections:
            return None
        cable_row = physical_line_sections.get(section_id)
        if cable_row is None:
            return None

        location = str(row.get("Location") or "").strip().upper()
        primary_phases, secondary_phases = winding_phases
        phases = primary_phases if location == "L" else secondary_phases

        equipment = self._map_stacked_cable_equipment(cable_row, phases)
        if equipment is None:
            return None
        length = self._map_stacked_cable_length(cable_row)

        secondary_name = self._synthetic_secondary_bus_name(from_bus.name)
        # This is an implicit transformer terminal, never an existing CYME node.  Always
        # create a new bus after selecting an unused name so it cannot electrically merge
        # with a real node that happens to use CYME's conventional "-2" suffix.
        secondary_bus = to_bus.model_copy(update={"name": secondary_name, "uuid": uuid4()})
        self.system.add_component(secondary_bus)

        cable_cls = (
            GeometryBranch
            if cable_row["cyme_section"] in ("OVERHEADLINE SETTING", "OVERHEAD BYPHASE SETTING")
            else MatrixImpedanceBranch
        )
        if cable_cls is GeometryBranch:
            equipment = self._narrow_geometry_equipment_to_phases(
                equipment, phases, section_id
            )

        if location == "S":
            cable_buses = [secondary_bus, to_bus]
            xfmr_from, xfmr_to = from_bus, secondary_bus
        else:
            cable_buses = [from_bus, secondary_bus]
            xfmr_from, xfmr_to = secondary_bus, to_bus

        # Unlike cyme_mapper._map_device_cable's fuse/switch/recloser pairing, this
        # cable is stacked only with a transformer - a Transformer.<name> and a
        # Line.<name> never share an OpenDSS namespace, so (unlike that fuse/switch
        # case) there's no collision to dodge and the cable keeps the plain
        # SectionID as its name.
        cable_line = cable_cls.model_construct(
            name=section_id,
            buses=cable_buses,
            length=length,
            phases=phases,
            equipment=equipment,
        )
        return cable_line, xfmr_from, xfmr_to

    def _synthetic_secondary_bus_name(self, from_bus_name):
        # CYME auto-numbers implicit nodes off a base node as "<base>-1", "<base>-2", etc.
        # The transformer's primary already carries that suffix (e.g. "2005-1"); its
        # missing secondary gets the next one off the same base ("2005-2"). If that
        # node already exists in the CYME model, use an explicit synthetic suffix instead.
        from_bus_name = str(from_bus_name)
        base, sep, suffix = from_bus_name.rpartition("-")
        if sep and suffix.isdigit():
            candidate = f"{base}-2"
        else:
            candidate = f"{from_bus_name}-2"

        if not self._bus_name_exists(candidate):
            return candidate

        synthetic_candidate = f"{candidate}_sec"
        collision_index = 2
        while self._bus_name_exists(synthetic_candidate):
            synthetic_candidate = f"{candidate}_sec_{collision_index}"
            collision_index += 1
        return synthetic_candidate

    def _bus_name_exists(self, name):
        try:
            self.system.get_component(component_type=DistributionBus, name=name)
        except Exception:
            return False
        return True

    def _map_stacked_cable_length(self, cable_row):
        if self.units == ModelUnitSystem.SI:
            length = Distance(float(cable_row["Length"]), "meter")
        else:
            length = Distance(float(cable_row["Length"]), "foot")
        if length <= 0:
            length = Distance(1e-6, "m" if self.units == ModelUnitSystem.SI else "ft")
        return length

    def _map_stacked_cable_equipment(self, cable_row, phases):
        cyme_section = cable_row.get("cyme_section")
        try:
            if cyme_section in ("UNDERGROUNDLINE SETTING", "OVERHEADLINEUNBALANCED SETTING"):
                equipment_name = f"{cable_row['LineCableID']}_{len(phases)}"
                return self.system.get_component(
                    component_type=MatrixImpedanceBranchEquipment, name=equipment_name
                )
            if cyme_section == "OVERHEADLINE SETTING":
                return self.system.get_component(
                    component_type=GeometryBranchEquipment, name=cable_row["LineCableID"]
                )
            if cyme_section == "OVERHEAD BYPHASE SETTING":
                return self.system.get_component(
                    component_type=GeometryBranchEquipment, name=cable_row["DeviceNumber"]
                )
        except Exception:
            return None
        return None

    def map_winding_phases(self, row, section_id_sections, equipment_row, phase, name=None):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]

        if equipment_row is None:
            print(
                f"Equipment row not found for transformer {row['EqID']}. Assuming 2 windings. {section}"
            )
            equipment_row = {"Type": "2"}

        primary_phases = []
        if "A" in phase:
            primary_phases.append(Phase.A)
        if "B" in phase:
            primary_phases.append(Phase.B)
        if "C" in phase:
            primary_phases.append(Phase.C)

        primary_bus_name = str(section["FromNodeID"])
        secondary_bus_name = str(section["ToNodeID"])
        name = name or self.map_name(row)

        if self._primary_is_delta(equipment_row, row):
            # Same phase-consistency check/recovery as the secondary case below —
            # a delta primary reporting only 1 phase conductor is exactly as
            # ambiguous as a delta secondary reporting one: CYME sometimes really
            # does mean a single-wire delta drop (primary and secondary tapped on
            # the exact same line phase), but it also sometimes just fails to
            # export the primary's second conductor for a genuine 2-wire delta tap
            # (verified directly against a real CYME export: neither the section's
            # own Phase field nor any of the transformer's other phase-adjacent
            # fields — ODPrimPh, PrimaryCornerGroundedPhase,
            # SecondaryCornerGroundedPhase — carried the missing phase for one such
            # case). Since the two can't be told apart from the data on hand,
            # this always raises the same "Phase consistency" warning
            # _apply_phase_consistency already logs for the secondary case,
            # rather than silently trusting the single-wire assumption.
            primary_phases = self._apply_phase_consistency(
                name, "primary", primary_phases, True, primary_bus_name,
                section_id_sections, self._downstream_phases,
            )

        secondary_phases = list(primary_phases)

        if self._secondary_is_delta(equipment_row, row):
            # Delta secondary spans multiple conductors; discover the full set from the downstream
            # topology, which may include phases not recorded in the section's own Phase field.
            # This also enforces the same minimum phase-count rule (>= 2 for 1-phase delta,
            # >= 3 for 2- or 3-phase delta) and logs a warning whenever a phase had to be
            # recovered from downstream conductors instead of the section's own Phase field.
            secondary_phases = self._apply_phase_consistency(
                name, "secondary", primary_phases, True, secondary_bus_name,
                section_id_sections, self._downstream_phases,
            )
        elif len(primary_phases) == 2:
            # Two-phase section with a wye secondary: the secondary wye winding serves only one
            # of the delta's two conductors — whichever the downstream circuit actually uses.
            downstream = self._downstream_phases(secondary_bus_name, section_id_sections)
            if downstream:
                secondary_phases = downstream

        # TODO Center tapped/Split phase not supported
        return [primary_phases, secondary_phases]

    # ------------------------------------------------------------------
    # Connection-type helpers
    # ------------------------------------------------------------------

    _CONN_MAP = {
        0: "Yg_Yg", 1: "D_Yg", 2: "D_D", 3: "Y_Y", 4: "DO_DO", 5: "YO_D",
        6: "Yg_D", 7: "D_Y", 8: "Y_D", 9: "Yg_Y", 10: "Y_Yg", 11: "Yg_Zg",
        12: "D_Zg", 13: "Zg_Yg", 99: "Equip_Connection",
    }
    _PHASE_SHIFT_CONN_MAP = {"0": "Yg_Yg", "1": "D_Yg", "2": "D_Yg", "11": "D_Y"}

    def _conn_string(self, equipment_row, network_row) -> str:
        """The "<primary>_<secondary>" connection-type string (e.g. "D_Yg")
        for this transformer, decoded from the equipment record's Conn code
        (or, for Conn=99/"Equip_Connection", the network row's own Conn
        override, or the equipment's PhaseShiftType as a last resort) — see
        _CONN_MAP/_PHASE_SHIFT_CONN_MAP.
        """
        conn_val = str(equipment_row.get("Conn", "")).split(".")[0]
        if not conn_val.isdigit():
            return "Y_Y"
        conn_int = int(conn_val)
        if conn_int == 99:
            net_conn = str(network_row.get("Conn", "")).split(".")[0]
            if net_conn.isdigit() and int(net_conn) != 99:
                return self._CONN_MAP.get(int(net_conn), "Y_Y")
            ps = str(equipment_row.get("PhaseShiftType", "0")).split(".")[0]
            return self._PHASE_SHIFT_CONN_MAP.get(ps, "Yg_Yg")
        return self._CONN_MAP.get(conn_int, "Y_Y")

    def _primary_is_delta(self, equipment_row, network_row):
        """Return True if the primary winding connection is delta."""
        conn_string = self._conn_string(equipment_row, network_row)
        primary_type = conn_string.split("_")[0] if "_" in conn_string else ""
        return "D" in primary_type

    def _secondary_is_delta(self, equipment_row, network_row):
        """Return True if the secondary winding connection is delta."""
        conn_string = self._conn_string(equipment_row, network_row)
        secondary_type = conn_string.split("_")[1] if "_" in conn_string else ""
        return "D" in secondary_type

    def map_equipment(self, row, equipment_row, phase):
        mapper = DistributionTransformerEquipmentMapper(self.system)
        if equipment_row is not None:
            equipment = mapper.parse(equipment_row, row, phase)
            if equipment is not None:
                return equipment
        return None


class DistributionTransformerByPhaseMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "TRANSFORMER BYPHASE SETTING"

    def parse(self, row, used_sections, section_id_sections, equipment_data):
        additional_transformers = []

        for phase in ["1", "2", "3"]:
            if (
                row["PhaseTransformerID" + phase] is None
                or row["PhaseTransformerID" + phase] == ""
            ):
                continue
            equipment_row = equipment_data.get(row["PhaseTransformerID" + phase], None)

            name = self.map_name(row, phase)
            equipment = self.map_equipment(row, phase, equipment_row)
            buses = self.map_buses(row, section_id_sections, equipment.is_center_tapped)
            winding_phases = self.map_winding_phases(
                row, phase, equipment_row, equipment, section_id_sections, name
            )

            try:
                used_sections.add(row["SectionID"])
                additional_transformers.append(
                    DistributionTransformer.model_construct(
                        name=name, buses=buses, winding_phases=winding_phases, equipment=equipment
                    )
                )
            except Exception as e:
                logger.warning(
                    f"Failed to add additional transformer {name} for phase {phase} on {row['SectionID']}: {e}"
                )
                continue
        return additional_transformers

    def map_name(self, row, phase):
        return f"{row['PhaseTransformerID' + phase]}_{row['SectionID']}"

    def map_buses(self, row, section_id_sections, is_center_tapped=False):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]

        from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)
        if is_center_tapped:
            return [from_bus, to_bus, to_bus]
        return [from_bus, to_bus]

    def map_winding_phases(
        self, row, phase, equipment_row, equipment=None, section_id_sections=None, name=None
    ):
        if equipment_row is None:
            print(
                f"Equipment row not found for transformer {row['PhaseTransformerID' + phase]}. Assuming 2 windings."
            )
            equipment_row = {"Type": 2}

        phase_to_enum = {"1": Phase.A, "2": Phase.B, "3": Phase.C}
        primary_phase = phase_to_enum[phase]

        # For delta windings, include the other conductor from the section Phase field
        other_conductor = None
        section = {}
        if equipment is not None and section_id_sections is not None:
            section = section_id_sections.get(str(row["SectionID"]), {})
            section_phase_str = section.get("Phase", "")
            char_for_primary = {"1": "A", "2": "B", "3": "C"}[phase]
            for other_char, other_enum in [("A", Phase.A), ("B", Phase.B), ("C", Phase.C)]:
                if other_char != char_for_primary and other_char in section_phase_str:
                    other_conductor = other_enum
                    break

        num_windings = 2
        windings_list = []
        for i in range(num_windings):
            winding_phases = [primary_phase]
            if equipment is not None:
                winding = (
                    equipment.windings[i] if i < len(equipment.windings) else equipment.windings[0]
                )
                if winding.connection_type == ConnectionType.DELTA:
                    if other_conductor is not None:
                        winding_phases = [primary_phase, other_conductor]
                    elif section_id_sections is not None:
                        # A 1-phase delta winding needs >= 2 physical conductors, but the
                        # section's own Phase field only lists this one. Applies to the
                        # primary (i==0) exactly as much as the secondary/tertiary: CYME
                        # sometimes really does mean a single-wire delta drop (primary and
                        # secondary on the exact same line phase), but it also sometimes
                        # just fails to export the second conductor for a genuine 2-wire
                        # delta tap — the two can't be told apart from the data on hand
                        # (verified directly against a real CYME export), so this always
                        # raises the same "Phase consistency" warning via
                        # _apply_phase_consistency rather than silently trusting the
                        # single-wire assumption either way. Trace downstream of the
                        # winding's own bus (FromNodeID for the primary, ToNodeID for a
                        # secondary/tertiary) for the missing companion phase.
                        winding_label = "primary" if i == 0 else "secondary"
                        trace_bus = section.get("FromNodeID") if i == 0 else section.get("ToNodeID")
                        winding_phases = self._apply_phase_consistency(
                            name or self.map_name(row, phase),
                            winding_label,
                            [primary_phase], True, str(trace_bus),
                            section_id_sections, self._downstream_phases,
                        )
            windings_list.append(winding_phases)
        return windings_list

    def map_equipment(self, row, phase, equipment_row):
        mapper = DistributionTransformerEquipmentMapper(self.system)
        if equipment_row is not None:
            equipment = mapper.parse(equipment_row, row, phase)
            if equipment is not None:
                return equipment
        return None


class DistributionTransformerThreeWindingMapper(CymeMapper):
    def __init__(self, system, units=ModelUnitSystem):
        super().__init__(system, units=units)

    cyme_file = "Network"
    cyme_section = "THREE WINDING TRANSFORMER SETTING"

    def parse(self, row, used_sections, section_id_sections, equipment_data):
        equipment_row = equipment_data.get(row["EqID"], None)
        name = self.map_name(row)
        buses = self.map_buses(row, section_id_sections)
        winding_phases = self.map_winding_phases(row, section_id_sections)
        equipment = self.map_equipment(row, equipment_row)
        try:
            used_sections.add(row["SectionID"])
            return DistributionTransformer.model_construct(
                name=name, buses=buses, winding_phases=winding_phases, equipment=equipment
            )
        except Exception as e:
            logger.warning(f"Failed to create DistributionTransformer {name}: {e}")
            return None

    def map_name(self, row):
        device_number = str(row.get("DeviceNumber") or "").strip()
        if device_number:
            return device_number
        return f"{row['EqID']}_{row['SectionID']}"

    def map_buses(self, row, section_id_sections):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        from_bus_name = section["FromNodeID"]
        to_bus_name = section["ToNodeID"]
        tertiary_bus = row["TertiaryNodeID"]

        from_bus = self.system.get_component(component_type=DistributionBus, name=from_bus_name)
        to_bus = self.system.get_component(component_type=DistributionBus, name=to_bus_name)

        tertiary_bus = self.system.get_component(component_type=DistributionBus, name=tertiary_bus)
        if tertiary_bus.phases == []:
            tertiary_bus.phases = to_bus.phases

        return [from_bus, to_bus, tertiary_bus]

    def map_winding_phases(self, row, section_id_sections):
        section_id = str(row["SectionID"])
        section = section_id_sections[section_id]
        phase = section["Phase"]
        windings_list = []

        num_windings = 3
        for i in range(num_windings):
            winding_phases = []
            if "A" in phase:
                winding_phases.append(Phase.A)
            if "B" in phase:
                winding_phases.append(Phase.B)
            if "C" in phase:
                winding_phases.append(Phase.C)
            windings_list.append(winding_phases)
        return windings_list

    def map_equipment(self, row, equipment_row):
        mapper = DistributionTransformerThreeWindingEquipmentMapper(self.system)
        if equipment_row is not None:
            equipment = mapper.parse(equipment_row, row)
            if equipment is not None:
                return equipment
        return None
