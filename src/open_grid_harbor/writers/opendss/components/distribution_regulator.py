from gdm.distribution import DistributionSystem
from gdm.distribution.enums import ConnectionType, Phase
from infrasys import Component

from open_grid_harbor.writers.opendss.opendss_mapper import OpenDSSMapper
from open_grid_harbor.enumerations import OpenDSSFileTypes

# A delta-connected single-phase winding spans two line terminals, not one —
# e.g. phase A -> terminals 1 and 2 (A-B pair), B -> 2 and 3, C -> 3 and 1.
# Applies to either winding now that a regulator's secondary can be delta
# too (see the CYME reader's map_equipment: secondary always mirrors the
# primary's connection type), not just the primary as before — the same
# per-phase pairing is also used for the RegControl's own sensing Bus= (see
# writers/opendss/controllers/distribution_regulator_controller.py).
DELTA_PHASE_PAIR_TERMINALS: dict[str, str] = {
    "A": ".1.2",
    "B": ".2.3",
    "C": ".3.1",
}


class DistributionRegulatorMapper(OpenDSSMapper):
    def __init__(self, model: Component, system: DistributionSystem):
        super().__init__(model, system)

    altdss_name = "Transformer_XfmrCode"
    altdss_composition_name = "Transformer"
    opendss_file = OpenDSSFileTypes.TRANSFORMERS_FILE.value

    def map_in_service(self):
        self.opendss_dict["Enabled"] = self.model.in_service

    def map_name(self):
        self.opendss_dict["Name"] = self.get_opendss_safe_name(self.model.name)

    def _winding_is_delta(self, winding_index: int) -> bool:
        try:
            conn = self.model.equipment.windings[winding_index].connection_type
            return conn == ConnectionType.DELTA or getattr(conn, "value", conn) == "DELTA"
        except (AttributeError, IndexError):
            return False

    def map_buses(self):
        buses_and_phases = []
        is_center_tapped = self.model.equipment.is_center_tapped

        if is_center_tapped:
            bus_names = [self.get_opendss_safe_name(b.name) for b in self.model.buses]
            dss_phases = "".join(self.phase_map[p] for p in self.model.winding_phases[0])
            buses_and_phases = [
                bus_names[0] + dss_phases,
                bus_names[1] + ".1.0",
                bus_names[2] + ".0.2",
            ]
        else:
            for i, (bus, winding_phases) in enumerate(
                zip(self.model.buses, self.model.winding_phases)
            ):
                bus_name = self.get_opendss_safe_name(bus.name)
                if len(winding_phases) == 1 and self._winding_is_delta(i):
                    # Delta winding: single phase (e.g. Phase.A) maps to two terminals.
                    phase = winding_phases[0]
                    phase_str = getattr(phase, "value", str(phase))
                    dss_phases = DELTA_PHASE_PAIR_TERMINALS.get(phase_str, self.phase_map[phase])
                else:
                    dss_phases = "".join(self.phase_map[p] for p in winding_phases)
                buses_and_phases.append(bus_name + dss_phases)

        self.opendss_dict["Bus"] = buses_and_phases

    def map_winding_phases(self):
        # Each regulator unit is always single-phase in OpenDSS regardless of primary connection.
        self.opendss_dict["Phases"] = 1

    def map_equipment(self):
        equipment = self.model.equipment
        self.opendss_dict["XfmrCode"] = self.get_opendss_safe_name(equipment.name)

    def map_controllers(self):
        ...
