import time

from gdm.distribution.distribution_system import DistributionSystem
from open_grid_harbor.readers.reader import AbstractReader
from open_grid_harbor.readers.cyme.utils import read_cyme_data, network_truncation
import open_grid_harbor.readers.cyme as cyme_mapper
from loguru import logger
from pydantic import ValidationError
from rich.console import Console
from infrasys import Component
from rich.table import Table
from collections import defaultdict, deque

from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.components import DistributionVoltageSource
from gdm.distribution.components.distribution_transformer import DistributionTransformer
from gdm.distribution.components.distribution_regulator import DistributionRegulator as _DistributionRegulator
from gdm.distribution.enums import ConnectionType, VoltageTypes
from gdm.quantities import Voltage
from open_grid_harbor.constants import LL_LN_CONVERSION_FACTOR
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


class Reader(AbstractReader):
    # Order of components is important
    component_types = [
        "DistributionBus",  # First as other components connect to buses
        "DistributionVoltageSource",
        "BareConductorEquipment",
        "MatrixImpedanceBranchEquipment",  # Before fuse/switch/recloser so cable equipment is available when they model an upstream cable segment
        "GeometryBranchEquipment",
        "GeometryBranchByPhaseEquipment",
        "MatrixImpedanceRecloserEquipment",
        "MatrixImpedanceRecloser",
        "MatrixImpedanceSwitchEquipment",
        "MatrixImpedanceSwitch",
        "MatrixImpedanceFuseEquipment",
        "MatrixImpedanceFuse",
        "DistributionCapacitor",
        "DistributionLoad",
        "DistributionRegulator",  # Before any branch/line mappers so regulator sections are in used_sections before lines are created
        "DistributionTransformerByPhase",  # Before line mappers so transformer sections are in used_sections before lines are created
        "DistributionTransformer",
        "DistributionTransformerThreeWinding",
        "GeometryBranch",
        "MatrixImpedanceBranch",  # This must be last as it includes a catch-all for unrecognized branches
        "DistributionSolar",
        "DistributionBattery",
    ]

    def __init__(
        self,
        network_file,
        equipment_file,
        load_file,
        load_model_id=None,
        substation_names=None,
        feeder_names=None,
        raise_on_validation_error=False,
    ):
        self.validation_errors = []
        self.raise_on_validation_error = raise_on_validation_error
        self.system = DistributionSystem(auto_add_composed_components=True)
        self.read(
            network_file,
            equipment_file,
            load_file,
            load_model_id,
            substation_names=substation_names,
            feeder_names=feeder_names,
        )

    def _get_unit_system(self, network_file):
        # Default to SI if unit system not specified in file
        with open(network_file, "r") as f:
            for line in f:
                if f"[{ModelUnitSystem.SI.value}]" in line:
                    return ModelUnitSystem.SI
        return ModelUnitSystem.IMPERIAL

    def _build_section_maps(self, network_file):
        node_feeder_map = {}
        node_substation_map = {}
        section_data = read_cyme_data(
            network_file,
            "SECTION",
            node_feeder_map=node_feeder_map,
            node_substation_map=node_substation_map,
            parse_feeders=True,
            parse_substation=True,
        )
        section_id_sections = section_data.set_index("SectionID").to_dict(orient="index")
        from_node_sections = (
            section_data.groupby("FromNodeID")
            .apply(lambda df: df.to_dict(orient="records"))
            .to_dict()
        )
        to_node_sections = (
            section_data.groupby("ToNodeID")
            .apply(lambda df: df.to_dict(orient="records"))
            .to_dict()
        )
        return (
            section_id_sections,
            from_node_sections,
            to_node_sections,
            node_feeder_map,
            node_substation_map,
        )

    def _build_cable_sections(self, network_file):
        """Map SectionID -> physical cable row (UNDERGROUNDLINE/OVERHEADLINEUNBALANCED SETTING).

        Used by fuse/switch/recloser mappers to detect when their section also carries a
        physical cable segment that must be modeled as a separate upstream Line.
        """
        cable_sections = {}
        for cyme_section in ["UNDERGROUNDLINE SETTING", "OVERHEADLINEUNBALANCED SETTING"]:
            data = read_cyme_data(network_file, cyme_section)
            for row in data.to_dict(orient="records"):
                section_id = str(row["SectionID"])
                cable_sections[section_id] = {**row, "cyme_section": cyme_section}
        return cable_sections

    def _build_physical_line_sections(self, network_file, cable_sections):
        """Map SectionID -> physical conductor row, covering every line representation CYME
        can attach to a section (matrix-impedance cables plus geometry-based overhead lines).

        Used by the transformer mapper to detect when a transformer's SectionID also carries
        a conductor row: CYME's TRANSFORMER SETTING only records a FromNodeID (no secondary
        node field), so when the section is shared with a physical line, the transformer's
        real secondary terminal isn't the section's ToNodeID — that belongs to the far end of
        the conductor. The missing secondary bus must be synthesized.
        """
        physical_line_sections = dict(cable_sections)
        for cyme_section in ["OVERHEADLINE SETTING", "OVERHEAD BYPHASE SETTING"]:
            data = read_cyme_data(network_file, cyme_section)
            for row in data.to_dict(orient="records"):
                section_id = str(row["SectionID"])
                physical_line_sections[section_id] = {**row, "cyme_section": cyme_section}
        return physical_line_sections

    def _get_mapper(self, component_type, unit_system):
        mapper_name = component_type + "Mapper"
        if not hasattr(cyme_mapper, mapper_name):
            logger.warning(f"Mapper {mapper_name} not found. Skipping.")
            return None, mapper_name
        mapper = getattr(cyme_mapper, mapper_name)(self.system, units=unit_system)
        return mapper, mapper_name

    def _get_mapper_sections(self, mapper):
        all_cyme_sections = mapper.cyme_section
        if isinstance(all_cyme_sections, str):
            all_cyme_sections = [all_cyme_sections]
        return all_cyme_sections

    def _build_bus_configuration_map(self, network_file, equipment_file, section_id_sections):
        """Return {bus_name: 'D' or 'Y'} by BFS from source nodes.

        The configuration (delta vs wye) is determined solely by transformer secondary connections.
        Source nodes default to 'Y' (utility sources are grounded-wye). Every bus downstream of a
        delta-secondary transformer is 'D'; every bus downstream of a wye-secondary is 'Y'.
        """
        import networkx as nx

        connection_map = {
            0: "Yg_Yg", 1: "D_Yg", 2: "D_D", 3: "Y_Y", 4: "DO_DO",
            5: "YO_D", 6: "Yg_D", 7: "D_Y", 8: "Y_D", 9: "Yg_Y",
            10: "Y_Yg", 11: "Yg_Zg", 12: "D_Zg", 13: "Zg_Yg", 14: "Zg_D",
            15: "Yg_CT", 16: "D_CT", 17: "Yg_DCT", 18: "D_DCT", 19: "Y_DCT",
            20: "DO_DOCT", 21: "YO_DOCT", 22: "DO_YO", 23: "Yg_Dn",
            24: "Y_Dn", 25: "D_Dn", 26: "Zg_Dn", 27: "Dn_Yg", 28: "Dn_Y",
            29: "Dn_D", 30: "Dn_Dn", 31: "Dn_Zg", 99: "Equip_Connection",
        }
        phase_shift_conn_map = {"0": "Yg_Yg", "1": "D_Yg", "2": "D_Yg", "11": "D_Y"}

        G = nx.DiGraph()
        for section in section_id_sections.values():
            G.add_edge(str(section["FromNodeID"]), str(section["ToNodeID"]))

        try:
            xfmr_settings_df = read_cyme_data(network_file, "TRANSFORMER SETTING")
            xfmr_equip_df = read_cyme_data(equipment_file, "TRANSFORMER", index_col="ID")
            xfmr_equip_df = xfmr_equip_df[~xfmr_equip_df.index.duplicated(keep="last")]
            xfmr_equip_dict = xfmr_equip_df.to_dict("index")
        except Exception:
            xfmr_settings_df = None
            xfmr_equip_dict = {}

        secondary_configs = {}
        if xfmr_settings_df is not None and not xfmr_settings_df.empty:
            for _, xfmr_row in xfmr_settings_df.iterrows():
                section_id = str(xfmr_row["SectionID"])
                section = section_id_sections.get(section_id)
                if section is None:
                    continue
                secondary_bus = str(section["ToNodeID"])
                eq_id = str(xfmr_row.get("EqID", "")).strip()
                equipment_row = xfmr_equip_dict.get(eq_id)
                if equipment_row is None:
                    secondary_configs[secondary_bus] = "Y"
                    continue
                raw_conn = equipment_row.get("Conn", 0)
                try:
                    conn_num = int(float(str(raw_conn))) if str(raw_conn).strip() else 0
                except (ValueError, TypeError):
                    conn_num = 0
                if conn_num == 99:
                    net_conn = xfmr_row.get("Conn")
                    net_conn_str = str(net_conn).strip() if net_conn is not None else ""
                    if net_conn_str and net_conn_str.isdigit():
                        conn_string = connection_map.get(int(net_conn_str), "Yg_Yg")
                    else:
                        phase_shift = str(equipment_row.get("PhaseShiftType", "0")).split(".")[0]
                        conn_string = phase_shift_conn_map.get(phase_shift, "Yg_Yg")
                else:
                    conn_string = connection_map.get(conn_num, "Yg_Yg")
                parts = conn_string.split("_", 1)
                secondary_type = parts[1] if len(parts) > 1 else "Yg"
                is_delta = secondary_type.startswith("D") and "CT" not in secondary_type
                secondary_configs[secondary_bus] = "D" if is_delta else "Y"

        source_nodes = [n for n in G.nodes() if G.in_degree(n) == 0]
        bus_config = {src: "Y" for src in source_nodes}
        visited = set(source_nodes)
        queue = deque(source_nodes)
        while queue:
            current = queue.popleft()
            current_config = bus_config.get(current, "Y")
            for successor in G.successors(current):
                if successor in visited:
                    continue
                visited.add(successor)
                bus_config[successor] = secondary_configs.get(successor, current_config)
                queue.append(successor)
        return bus_config

    def _build_argument_handler(
        self,
        section_id_sections,
        from_node_sections,
        to_node_sections,
        node_feeder_map,
        node_substation_map,
        used_sections,
        load_file,
        load_record,
        equipment_file,
        network_file,
        cyme_section,
        cable_sections,
        physical_line_sections,
        bus_config_map,
    ):
        return {
            "DistributionCapacitorMapper": lambda: [section_id_sections],
            "DistributionBusMapper": lambda: [
                from_node_sections,
                to_node_sections,
                node_feeder_map,
                node_substation_map,
            ],
            "DistributionVoltageSourceMapper": lambda: [],
            "DistributionLoadMapper": lambda: [
                section_id_sections,
                read_cyme_data(load_file, "LOADS", index_col="DeviceNumber"),
                load_record,
            ],
            "GeometryBranchMapper": lambda: [used_sections, section_id_sections, cyme_section],
            "BareConductorEquipmentMapper": lambda: [],
            "GeometryBranchEquipmentMapper": lambda: [
                read_cyme_data(equipment_file, "SPACING TABLE FOR LINE", index_col="ID")
            ],
            "MatrixImpedanceSwitchEquipmentMapper": lambda: [],
            "MatrixImpedanceSwitchMapper": lambda: [
                used_sections, section_id_sections, physical_line_sections
            ],
            "MatrixImpedanceFuseEquipmentMapper": lambda: [],
            "MatrixImpedanceFuseMapper": lambda: [
                used_sections, section_id_sections, physical_line_sections
            ],
            "MatrixImpedanceRecloserEquipmentMapper": lambda: [],
            "MatrixImpedanceRecloserMapper": lambda: [
                used_sections, section_id_sections, physical_line_sections
            ],
            "GeometryBranchByPhaseEquipmentMapper": lambda: [
                read_cyme_data(equipment_file, "SPACING TABLE FOR LINE", index_col="ID")
            ],
            "DistributionTransformerThreeWindingMapper": lambda: [
                used_sections,
                section_id_sections,
                read_cyme_data(
                    equipment_file, "THREE WINDING TRANSFORMER", index_col="ID"
                ).pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
            ],
            "DistributionTransformerMapper": lambda: [
                used_sections,
                section_id_sections,
                read_cyme_data(equipment_file, "TRANSFORMER", index_col="ID").pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
                physical_line_sections,
            ],
            "DistributionTransformerByPhaseMapper": lambda: [
                used_sections,
                section_id_sections,
                read_cyme_data(equipment_file, "TRANSFORMER", index_col="ID").pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
            ],
            "DistributionRegulatorMapper": lambda: [
                used_sections,
                section_id_sections,
                read_cyme_data(equipment_file, "REGULATOR", index_col="ID").to_dict("index"),
                physical_line_sections,
                bus_config_map,
            ],
            "MatrixImpedanceBranchEquipmentMapper": lambda: [],
            "MatrixImpedanceBranchMapper": lambda: [
                used_sections,
                section_id_sections,
                cyme_section,
            ],
            "DistributionSolarMapper": lambda: [
                section_id_sections,
                read_cyme_data(
                    equipment_file, "ELECTRONIC CONVERTER GENERATOR", index_col="ID"
                ).to_dict("index"),
                # A co-located solar+storage site shares one DeviceNumber across two
                # CONVERTER rows (DeviceType 37 = PV, 80 = BESS) — verified directly
                # against DEV1006, which has a 20.62 kW (type 37) and a 6 kW
                # (type 80) row. Deduplicating on DeviceNumber alone let the BESS row
                # win and silently overwrote the PV converter data with the BESS's.
                # Exclude BESS rows here so the solar mapper only ever sees its own.
                read_cyme_data(network_file, "CONVERTER", index_col="DeviceNumber").pipe(lambda df: df[df["DeviceType"] != "80"] if not df.empty else df).pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
                # Same DeviceNumber collision as CONVERTER above, and the more
                # consequential one: ActiveGeneration here is what actually becomes
                # DistributionSolar.active_power. DEV1006's DGGENERATIONMODEL rows
                # are 20.62 kW (type 37, PV) and 6 kW (type 80, BESS) — without this
                # filter the BESS row wins the dedup and the solar gets modeled at
                # the battery's 6 kW instead of its own 20.62 kW.
                read_cyme_data(network_file, "DGGENERATIONMODEL", index_col="DeviceNumber").pipe(lambda df: df[df["DeviceType"] != "80"] if not df.empty else df).pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
            ],
            "DistributionBatteryMapper": lambda: [
                section_id_sections,
                read_cyme_data(equipment_file, "BESS", index_col="ID").to_dict("index"),
                # See the solar mapper above: keep only the BESS (DeviceType 80)
                # CONVERTER row for a shared DeviceNumber, so a co-located PV
                # converter row can't be picked up here instead.
                read_cyme_data(network_file, "CONVERTER", index_col="DeviceNumber").pipe(lambda df: df[df["DeviceType"] == "80"] if not df.empty else df).pipe(lambda df: df[~df.index.duplicated(keep="last")]).to_dict("index"),
            ],
        }

    def _flatten_components(self, components):
        filtered = [c for c in components if c is not None]
        return [item for c in filtered for item in (c if isinstance(c, list) else [c])]

    def _add_components_if_missing(self, components):
        for comp in components:
            if not self.system.has_component(comp):
                comp = self._deduplicate_name(comp)
                self.system.add_component(comp)

    def _deduplicate_name(self, comp):
        """Rename comp if another component of the same type already uses its name.

        CYME source data occasionally contains duplicate SectionIDs (e.g. two devices
        stacked on the same section), which otherwise produces two components with the
        same name and breaks any later by-name lookup (get_component raises
        ISOperationNotAllowed). Detect that here, warn, and suffix the name to keep it
        unique instead of failing the whole conversion.
        """
        comp_type = type(comp)
        name = comp.name
        if not self.system.list_components_by_name(comp_type, name):
            return comp

        suffix = 2
        new_name = f"{name}_{suffix}"
        while self.system.list_components_by_name(comp_type, new_name):
            suffix += 1
            new_name = f"{name}_{suffix}"

        logger.warning(
            f"Duplicate {comp_type.__name__} name '{name}' found; renaming to '{new_name}' "
            "to keep component names unique."
        )
        return comp.model_copy(update={"name": new_name})

    def _parse_components_for_mapper(self, mapper, data, args):
        def parse_row(row):
            return mapper.parse(row, *args)

        return self._flatten_components(data.apply(parse_row, axis=1))

    def _parse_phase_components(self, mapper, data):
        phases = []
        all_components = []
        for phase in ["A", "B", "C"]:
            phases.append(phase)
            all_components.extend(self._parse_components_for_mapper(mapper, data, [phases]))
        return all_components

    def _post_process_network(self, substation_names, feeder_names):
        self.serialize_parallel_branches()

        self.assign_bus_voltages()

        if substation_names is not None or feeder_names is not None:
            self.system = network_truncation(
                self.system, substation_names=substation_names, feeder_names=feeder_names
            )
            print("Finished truncation")

        for component_type in self.system.get_component_types():
            components = self.system.get_components(component_type)
            for c in components:
                if not self.system.has_component(c):
                    self.system.add_component(c)

    def read(
        self,
        network_file,
        equipment_file,
        load_file,
        load_model_id=None,
        substation_names=None,
        feeder_names=None,
    ):
        phase_elements = {
            "MatrixImpedanceBranchEquipmentMapper",
            "MatrixImpedanceRecloserEquipmentMapper",
            "MatrixImpedanceSwitchEquipmentMapper",
            "MatrixImpedanceFuseEquipmentMapper",
        }

        load_record = {}
        used_sections = set()

        (
            section_id_sections,
            from_node_sections,
            to_node_sections,
            node_feeder_map,
            node_substation_map,
        ) = self._build_section_maps(network_file)
        cable_sections = self._build_cable_sections(network_file)
        physical_line_sections = self._build_physical_line_sections(network_file, cable_sections)
        bus_config_map = self._build_bus_configuration_map(
            network_file, equipment_file, section_id_sections
        )

        unit_system = self._get_unit_system(network_file)

        for component_type in self.component_types:
            logger.info(f"Parsing Type: {component_type}")
            mapper, mapper_name = self._get_mapper(component_type, unit_system)
            if mapper is None:
                continue

            cyme_file = mapper.cyme_file
            all_cyme_sections = self._get_mapper_sections(mapper)

            # Timed per component_type (not per cyme_section within it).
            component_type_start = time.perf_counter()
            row_count = 0
            for cyme_section in all_cyme_sections:
                data = self._prepare_data(
                    cyme_file, cyme_section, load_model_id, network_file, equipment_file, load_file
                )
                row_count += len(data)

                argument_handler = self._build_argument_handler(
                    section_id_sections,
                    from_node_sections,
                    to_node_sections,
                    node_feeder_map,
                    node_substation_map,
                    used_sections,
                    load_file,
                    load_record,
                    equipment_file,
                    network_file,
                    cyme_section,
                    cable_sections,
                    physical_line_sections,
                    bus_config_map,
                )
                args = argument_handler.get(mapper_name, lambda: [])()
                if mapper_name in phase_elements:
                    components = self._parse_phase_components(mapper, data)
                else:
                    components = self._parse_components_for_mapper(mapper, data, args)
                self._add_components_if_missing(components)

            logger.info(
                f"  Parsed {component_type} ({row_count} row(s)) in "
                f"{time.perf_counter() - component_type_start:.2f}s"
            )

        self._post_process_network(substation_names, feeder_names)

        self._validate_model()

    def _add_components(self, components: list[Component]):
        """Internal method to add components to the system."""

        if components:
            for component in components:
                try:
                    component.__class__.model_validate(component.model_dump())
                except ValidationError as e:
                    for error in e.errors():
                        err_info = [
                            component.name,
                            component.__class__.__name__,
                            error["loc"][0] if error["loc"] else "On model validation",
                            error["type"],
                            error["msg"],
                        ]

                        self.validation_errors.append(err_info)

    def _validate_model(self):
        if self.validation_errors:
            error_table = Table(title="Validation warning summary")
            error_table.add_column("Model", justify="right", style="cyan", no_wrap=True)
            error_table.add_column("Type", style="green")
            error_table.add_column("Field", justify="right", style="bright_magenta")
            error_table.add_column("Error", style="bright_red")
            error_table.add_column("Message", justify="right", style="turquoise2")

            for row in self.validation_errors:
                print(row)
                error_table.add_row(*row)

            console = Console()
            console.print(error_table)
            if self.raise_on_validation_error:
                raise Exception(
                    "Validations errors occurred when running the script. See the table above"
                )
            logger.warning(
                f"Validation warnings detected in CYME reader: {len(self.validation_errors)} issue(s). "
                "Continuing because raise_on_validation_error=False."
            )

    def _prepare_data(
        self, cyme_file, cyme_section, load_model_id, network_file, equipment_file, load_file
    ):
        if cyme_file == "Network":
            data = read_cyme_data(network_file, cyme_section)
        elif cyme_file == "Equipment":
            data = read_cyme_data(equipment_file, cyme_section)
        elif cyme_file == "Load":
            data = read_cyme_data(load_file, cyme_section)
            if load_model_id is not None:
                if "LoadModelID" in data.columns:
                    data = data[data["LoadModelID"] == load_model_id]
                    logger.info(f"Filtered Load data by LoadModelID: {load_model_id}")
                else:
                    logger.warning("load_model_id specified but LoadModelID column not found in load data; skipping filter.")
            elif "LoadModelID" in data.columns:
                if len(data["LoadModelID"].unique()) > 1:
                    raise ValueError(
                        f"Multiple LoadModelIDs found in load data: {data['LoadModelID'].unique()}. Please specify load_model_id"
                    )

        else:
            raise ValueError(f"Unknown CYME file {cyme_file}")

        return data

    def get_system(self) -> DistributionSystem:
        return self.system

    def assign_bus_voltages(self):
        """
        Assign bus voltages by traversing the system from voltage sources outward using BFS.
        Voltage is assigned based on the voltage source and transformer ratings.
        """

        observed_buses = set()
        observed_components = set()

        bus_obj_map = self._create_bus_obj_map()

        bus_queue = self._start_queue_w_voltage_sources()

        while bus_queue:
            current_bus_name = bus_queue.popleft()
            current_voltage, current_voltage_type = self._get_current_bus_voltage(current_bus_name)
            observed_buses.add(current_bus_name)
            conn_objs = bus_obj_map[current_bus_name]
            for obj in conn_objs:
                if self._component_already_observed(obj, observed_components):
                    continue
                self._propagate_component_voltage(
                    obj,
                    current_bus_name,
                    current_voltage,
                    current_voltage_type,
                    observed_buses,
                    bus_queue,
                )

    def _get_current_bus_voltage(self, bus_name):
        current_bus = self.system.get_component(DistributionBus, name=bus_name)
        return current_bus.rated_voltage, current_bus.voltage_type

    def _component_already_observed(self, obj, observed_components):
        component_key = (obj.__class__.__name__, obj.name)
        if component_key in observed_components:
            return True
        observed_components.add(component_key)
        return False

    def _transformer_winding_voltage(self, winding):
        voltage = winding.rated_voltage
        voltage_type = winding.voltage_type
        if (
            winding.connection_type == ConnectionType.STAR
            and winding.num_phases > 1
            and voltage_type == VoltageTypes.LINE_TO_LINE
        ):
            voltage = Voltage(
                voltage.to("kilovolt").magnitude / LL_LN_CONVERSION_FACTOR,
                "kilovolt",
            )
            voltage_type = VoltageTypes.LINE_TO_GROUND
        return voltage, voltage_type

    def _assign_transformer_bus_voltage(self, obj, bus_index, bus, current_voltage):
        if obj.equipment is None:
            return
        for winding_index, winding in enumerate(obj.equipment.windings):
            voltage, voltage_type = self._transformer_winding_voltage(winding)
            if winding_index == bus_index and voltage != current_voltage:
                bus.voltage_type = voltage_type
                bus.rated_voltage = voltage
                logger.info(
                    f"Assigned voltage {voltage} and type {voltage_type} to bus {bus.name} based on transformer {obj.name} winding {winding_index}"
                )
                return

    def _propagate_component_voltage(
        self,
        obj,
        current_bus_name,
        current_voltage,
        current_voltage_type,
        observed_buses,
        bus_queue,
    ):
        is_transformer = obj.__class__.__name__ == "DistributionTransformer"
        for bus_index, bus in enumerate(obj.buses):
            if bus.name == current_bus_name:
                continue
            if is_transformer:
                self._assign_transformer_bus_voltage(obj, bus_index, bus, current_voltage)
            else:
                bus.rated_voltage = current_voltage
                bus.voltage_type = current_voltage_type

            if bus.name not in observed_buses:
                bus_queue.append(bus.name)

    def _start_queue_w_voltage_sources(self):
        bus_queue = deque()

        voltage_sources = list(self.system.get_components(DistributionVoltageSource))

        for vsource in voltage_sources:
            # DistributionVoltageSourceMapper encodes the nominal L-L kV (from the CYME
            # [SOURCE EQUIVALENT] Voltage field) in the equipment name as "bus-source:{kv}".
            # Use it as bus.rated_voltage so that BasekV in OpenDSS reflects the nominal
            # system voltage (e.g. 13.2 kV), not the operating voltage (e.g. 13.529 kV).
            # The per-phase operating voltages remain in equipment.sources for pu calculation.
            eq_name = vsource.equipment.name or ""
            try:
                nominal_kv_ll = float(eq_name.rsplit(":", 1)[1]) if ":" in eq_name else 0.0
            except (ValueError, IndexError):
                nominal_kv_ll = 0.0

            if nominal_kv_ll > 0:
                nominal_kv_ln = nominal_kv_ll / LL_LN_CONVERSION_FACTOR
                vsource.bus.rated_voltage = Voltage(nominal_kv_ln, "kilovolt")
            else:
                # Fallback: use operating voltage (pre-fix behaviour)
                vsource.bus.rated_voltage = vsource.equipment.sources[0].voltage

            vsource.bus.voltage_type = VoltageTypes.LINE_TO_GROUND
            bus_queue.append(vsource.bus.name)

        return bus_queue

    def _create_bus_obj_map(self):
        bus_obj_map = defaultdict(list)
        for component_type in self.system.get_component_types():
            component_list = list(self.system.get_components(component_type))
            for comp in component_list:
                if hasattr(comp, "buses"):
                    for bus in comp.buses:
                        bus_obj_map[bus.name].append(comp)

        return bus_obj_map

    def serialize_parallel_branches(self):
        """
        Detect parallel branches and serialize them by inserting new buses and copying components as needed.
        All non-transformer parallel branches are chained in series. Only transformers may remain in parallel.
        After serialization, validates that no non-transformer parallel edges remain and that parallel
        transformers do not overlap on phases.
        """

        parallel_components = self._get_parallel_components()

        for i, comps in enumerate(parallel_components):
            transformers, non_transformers = self._sort_parallel_components(comps)
            if transformers:
                self._serialize_parallel_with_transformers(i, transformers, non_transformers)
            else:
                self._serialize_parallel_without_transformers(i, non_transformers)

    def _clone_with_new_name(self, obj, new_name):
        values = {}
        for field in type(obj).model_fields:
            cur_val = getattr(obj, field)
            if field == "name":
                val = new_name
            elif field in ("uuid",):
                continue
            else:
                val = cur_val
            values[field] = val
        return type(obj).model_construct(**values)

    def _create_parallel_bus(self, base_bus, index, edge_index):
        new_bus = self._clone_with_new_name(base_bus, f"{base_bus.name}_{index}_{edge_index}")
        self.system.add_component(new_bus)
        return new_bus

    def _serialize_parallel_with_transformers(self, edge_index, transformers, non_transformers):
        xfmr_primary_base = transformers[0].buses[0]
        xfmr_primary = self._clone_with_new_name(
            xfmr_primary_base, f"{xfmr_primary_base.name}_primary"
        )
        self.system.add_component(xfmr_primary)
        xfmr_secondary = transformers[0].buses[1]

        for j, comp in enumerate(non_transformers):
            if j == 0:
                if len(non_transformers) > 1:
                    new_bus = self._create_parallel_bus(
                        non_transformers[j + 1].buses[1], j, edge_index
                    )
                    comp.buses[0] = new_bus
                comp.buses[1] = xfmr_primary
            elif j < len(non_transformers) - 1:
                comp.buses[1] = non_transformers[j - 1].buses[0]
                new_bus = self._create_parallel_bus(
                    non_transformers[j + 1].buses[1], j, edge_index
                )
                comp.buses[0] = new_bus
            else:
                comp.buses[1] = non_transformers[j - 1].buses[0]

        for comp in transformers:
            comp.buses[0] = xfmr_primary
            comp.buses[1] = xfmr_secondary

    def _serialize_parallel_without_transformers(self, edge_index, non_transformers):
        for j, comp in enumerate(non_transformers[:-1]):
            new_bus = self._create_parallel_bus(comp.buses[1], j, edge_index)
            comp.buses[1] = new_bus
            non_transformers[j + 1].buses[0] = new_bus

    def _get_parallel_edges(self):
        G = self.system.get_undirected_graph()
        edges = defaultdict(list)
        for u, v, key in G.edges(keys=True):
            edge_pair = tuple(sorted((u, v)))
            edges[edge_pair].append(key)
        return G, {edge: keys for edge, keys in edges.items() if len(keys) > 1}

    def _get_parallel_components(self) -> list[list[Component]]:
        G, parallel_edges = self._get_parallel_edges()

        def _all_same_transformer_type(edge, keys, edge_type):
            return all(
                G.get_edge_data(edge[0], edge[1], key)["type"] == edge_type
                for key in keys
            )

        parallel_edges = {
            edge: keys
            for edge, keys in parallel_edges.items()
            if not _all_same_transformer_type(edge, keys, DistributionTransformer)
            and not _all_same_transformer_type(edge, keys, _DistributionRegulator)
        }

        parallel_components = list()
        for edge in parallel_edges:
            comps = list()
            for key in parallel_edges[edge]:
                edge_data = G.get_edge_data(edge[0], edge[1], parallel_edges[edge][key])
                comps.append(self.system.get_component(edge_data["type"], edge_data["name"]))
            parallel_components.append(comps)

        return parallel_components

    def _sort_parallel_components(
        self, comps: list[Component]
    ) -> tuple[list[DistributionTransformer], list[Component]]:
        name_counts = defaultdict(int)
        for comp in comps:
            name_counts[comp.name] += 1

        seen_names = defaultdict(int)
        renamed_components = []
        for comp in comps:
            if name_counts[comp.name] > 1:
                new_name = f"{comp.name}_{seen_names[comp.name]}"
                # Use model_construct to avoid validation before assign_bus_voltages()
                # At this point buses have placeholder voltages, so pydantic validation would fail
                values = {}
                for field in type(comp).model_fields:
                    cur_val = getattr(comp, field)
                    if field == "name":
                        val = new_name
                    elif field in ("uuid",):
                        continue
                    else:
                        val = cur_val
                    values[field] = val
                new_comp = type(comp).model_construct(**values)
                self.system.add_component(new_comp)
                self.system.remove_component(comp)
                renamed_components.append(new_comp)
                seen_names[comp.name] += 1
            else:
                renamed_components.append(comp)

        # A DistributionRegulator is a separate GDM class from DistributionTransformer, but its
        # per-phase windings are just as legitimately parallel (each carries a different phase
        # between the same two buses) - see _get_parallel_components, which already excludes
        # regulator-only edges from serialization for the same reason. Omitting it here caused
        # a mixed edge (e.g. a regulator's phase windings plus a stacked switch/cable on the
        # same section) to fall through to _serialize_parallel_without_transformers, which
        # daisy-chains the regulator's phases through each other instead of keeping them
        # in parallel.
        transformer_types = (DistributionTransformer, _DistributionRegulator)
        transformers = [c for c in renamed_components if isinstance(c, transformer_types)]
        non_transformers = [
            c for c in renamed_components if not isinstance(c, transformer_types)
        ]

        return transformers, non_transformers
