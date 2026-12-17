"""Tests for DistributionTransformerMapper.map_stacked_cable's cable naming.

CYME sometimes records a physical conductor on the same SectionID as a
transformer device (Location='S'/'L' marks which end of the section the
transformer sits on) — map_stacked_cable models that conductor as a
separate Line in series with the transformer, synthesizing the
transformer's otherwise-undefined secondary bus.

cyme_mapper._map_device_cable (the analogous fuse/switch/recloser pairing)
names its cable "<SectionID>_cable" because a fuse/switch/recloser ALSO
serializes to an OpenDSS Line.<name> object, so an identical name would
collide in that shared namespace when DeviceNumber happens to equal
SectionID. A Transformer, though, always serializes to Transformer.<name>
— a completely separate OpenDSS namespace from Line.<name> — so there is
no such collision to dodge, and the cable should keep the plain SectionID
as its name.

Regression test: transformer DEV1010 sits on section
"2011" (Location=S) alongside a physical conductor to node "2011"
— that conductor used to come out as Line.2011_cable instead of the
expected Line.2011.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from gdm.distribution import DistributionSystem
from gdm.distribution.components.distribution_bus import DistributionBus
from gdm.distribution.enums import Phase
from gdm.distribution.equipment.matrix_impedance_branch_equipment import (
    MatrixImpedanceBranchEquipment,
)

from open_grid_harbor.readers.cyme.components.distribution_transformer import (
    DistributionTransformerMapper,
)
from open_grid_harbor.readers.cyme.constants import ModelUnitSystem


@pytest.fixture
def mapper() -> DistributionTransformerMapper:
    system = DistributionSystem(auto_add_composed_components=True)
    return DistributionTransformerMapper(system=system, units=ModelUnitSystem.IMPERIAL)


def _add_bus(mapper: DistributionTransformerMapper, name: str) -> DistributionBus:
    bus = DistributionBus.example().model_copy(update={"uuid": uuid4(), "name": name})
    mapper.system.add_component(bus)
    return bus


def test_map_stacked_cable_names_the_line_after_the_plain_section_id(
    mapper: DistributionTransformerMapper,
):
    from_bus = _add_bus(mapper, "2012-1")
    to_bus = _add_bus(mapper, "2011")
    equipment = MatrixImpedanceBranchEquipment.example().model_copy(
        update={"uuid": uuid4(), "name": "1A_1/0_ACSR_1"}
    )
    mapper.system.add_component(equipment)

    row = {"Location": "S"}
    physical_line_sections = {
        "2011": {
            "cyme_section": "UNDERGROUNDLINE SETTING",
            "LineCableID": "1A_1/0_ACSR",
            "Length": "103.0",
        }
    }

    result = mapper.map_stacked_cable(
        row, "2011", ([Phase.A], [Phase.A]), physical_line_sections, from_bus, to_bus
    )

    assert result is not None
    cable_line, xfmr_from, xfmr_to = result
    assert cable_line.name == "2011"
    # Location=S: transformer first (from_bus -> synthetic secondary), cable
    # second (synthetic secondary -> the section's real downstream node).
    assert xfmr_from is from_bus
    assert cable_line.buses[0] is xfmr_to
    assert cable_line.buses[1] is to_bus


def test_map_stacked_cable_returns_none_without_a_matching_physical_line_section(
    mapper: DistributionTransformerMapper,
):
    from_bus = _add_bus(mapper, "bus1")
    to_bus = _add_bus(mapper, "bus2")

    result = mapper.map_stacked_cable(
        {"Location": "S"}, "SEC1", ([Phase.A], [Phase.A]), {}, from_bus, to_bus
    )

    assert result is None
