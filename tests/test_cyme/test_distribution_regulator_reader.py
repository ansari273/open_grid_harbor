"""Tests for DistributionRegulatorMapper.map_equipment's kVA scaling.

A step-voltage regulator's CYME-rated (nameplate) kVA only covers its
series/boost winding, not the full line-through power it actually carries.
OpenDSS has no native "regulator" object — a regulator becomes a Transformer
plus a RegControl — so the equivalent Transformer's kVAs= must reflect the
line capacity (nameplate / max-boost-as-a-fraction), or every downstream
capacity figure (e.g. powerflow_results.csv's max_rating_amps) understates
it by roughly 1/max_boost. Verified end to end against a real feeder:
KVA=76.2, MaxBoost=10 -> kVAs=[762.0, 762.0] in the converted
Transformers.dss/TransformerCodes.dss.
"""

from __future__ import annotations

import pytest
from gdm.distribution.enums import ConnectionType, Phase

from open_grid_harbor.readers.cyme.components.distribution_regulator import (
    DistributionRegulatorMapper,
)

# map_equipment never touches self.system (only self.map_tap_position, which
# doesn't either) as long as equipment_row carries a positive KVLN — so a
# bare mapper with no real DistributionSystem, and buses=[None, None], is
# enough to exercise it in isolation.
_ROW = {"SectionID": "SEC1", "MaxBuck": "10", "MaxBoost": "10"}
_EQUIPMENT_ROW = {"KVA": "76.2", "KVLN": "2.771362586605081", "Taps": "32"}


@pytest.fixture
def mapper() -> DistributionRegulatorMapper:
    return DistributionRegulatorMapper(system=None)


def _winding_kva(equipment, index: int) -> float:
    return equipment.windings[index].rated_power.to("kilova").magnitude


def test_map_equipment_scales_kva_by_boost_percentage(mapper: DistributionRegulatorMapper):
    equipment = mapper.map_equipment(
        _ROW, _EQUIPMENT_ROW, phases=[Phase.A], buses=[None, None],
        regulator_name="TESTREG", primary_conn=ConnectionType.DELTA,
    )

    # 76.2 kVA nameplate / 10% boost -> 762 kVA equivalent transformer,
    # applied to both windings (matches a real feeder's DEV1004_A exactly).
    assert _winding_kva(equipment, 0) == pytest.approx(762.0)
    assert _winding_kva(equipment, 1) == pytest.approx(762.0)


def test_map_equipment_scales_by_max_boost_specifically_not_max_buck(
    mapper: DistributionRegulatorMapper,
):
    # Asymmetric buck/boost: only MaxBoost should drive the scaling.
    row = {**_ROW, "MaxBuck": "15", "MaxBoost": "5"}

    equipment = mapper.map_equipment(
        row, _EQUIPMENT_ROW, phases=[Phase.A], buses=[None, None],
        regulator_name="TESTREG", primary_conn=ConnectionType.DELTA,
    )

    assert _winding_kva(equipment, 0) == pytest.approx(76.2 / 0.05)


def test_map_equipment_falls_back_to_nameplate_kva_when_max_boost_is_zero(
    mapper: DistributionRegulatorMapper,
):
    row = {**_ROW, "MaxBoost": "0"}

    equipment = mapper.map_equipment(
        row, _EQUIPMENT_ROW, phases=[Phase.A], buses=[None, None],
        regulator_name="TESTREG", primary_conn=ConnectionType.DELTA,
    )

    # No division by zero, and no silent 0 kVA transformer — degrades to
    # the raw nameplate value.
    assert _winding_kva(equipment, 0) == pytest.approx(76.2)
