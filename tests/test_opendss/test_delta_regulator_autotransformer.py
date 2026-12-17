"""Tests for Writer._expand_delta_regulator_autotransformer — modeling a
delta-connected regulator's CYME-active phase as an OpenDSS autotransformer
(a small series winding jumpered back to the primary bus through a
near-zero-impedance Reactor) instead of two fully isolated windings, and an
inactive phase as a plain near-zero-impedance bypass Reactor with no
Transformer at all.

Verified end to end against a real feeder separately (only
DEV1004/DEV1013 phase A is in CYME's own PhaseON — matches a real
CYME regulator report showing TapA=14, TapB=0, TapC=0 for that unit): the
converted model solves cleanly and lands within ~2% of CYME's own reported
source power and regulated-bus voltage, versus the isolated-two-winding
model's much larger mismatch. These are focused unit tests for the
expansion logic itself, using lightweight stand-ins for the mapper objects
write.py actually works with (plain objects carrying just the
opendss_dict/altdss_name/altdss_composition_name/opendss_file attributes
_clone_mapper_like and friends touch) rather than a full CYME model, since
none of this logic depends on how the GDM model was built — only on the
already-populated opendss_dict shape and the regulator's own controllers.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gdm.distribution import DistributionSystem
from gdm.distribution.components.distribution_regulator import DistributionRegulator
from gdm.distribution.components.distribution_transformer import DistributionTransformer

from open_grid_harbor.writers.opendss.write import Writer

_JUMPER_Z = complex(0.0, Writer._REGULATOR_JUMPER_X_OHMS)


@pytest.fixture
def writer() -> Writer:
    return Writer(DistributionSystem(name="test", auto_add_composed_components=True))


def _mapper_like(**opendss_dict) -> SimpleNamespace:
    """A stand-in for a populated DistributionRegulatorMapper — write.py's
    expansion helpers only ever touch .opendss_dict plus the handful of
    plain attributes _clone_mapper_like copies.
    """
    return SimpleNamespace(
        opendss_dict=opendss_dict,
        altdss_name="Transformer_XfmrCode",
        altdss_composition_name="Transformer",
        opendss_file="Transformers.dss",
        substation="",
        feeder="",
    )


def _regulator(name: str, controller_name: str | None) -> DistributionRegulator:
    controllers = [SimpleNamespace(name=controller_name)] if controller_name else []
    return DistributionRegulator.model_construct(
        name=name, buses=[], winding_phases=[], equipment=None, controllers=controllers
    )


def _equipment_map() -> SimpleNamespace:
    # Mirrors a real delta regulator's populated XfmrCode dict before this
    # expansion touches it — kV/kVA/Conn matching both windings (secondary
    # mirrors primary — see the CYME reader's map_equipment), a standard
    # symmetric +-10% tap range on both.
    return SimpleNamespace(
        opendss_dict={
            "kV": [4.8, 4.8],
            "kVA": [762.0, 762.0],
            "Conn": ["delta", "delta"],
            "MaxTap": [1.1, 1.1],
            "MinTap": [0.9, 0.9],
            "Tap": [1.0, 1.0],
        },
        altdss_name="XfmrCode_X12X13X23",
        altdss_composition_name="XfmrCode",
        opendss_file="TransformerCodes.dss",
        substation="",
        feeder="",
    )


# ─── active phase → autotransformer ─────────────────────────────────────────


def test_active_delta_phase_becomes_autotransformer(writer: Writer):
    model = _regulator("NY1_A", "NY1_A_A")  # no _DISABLED marker → active
    model_map = _mapper_like(
        Name="NY1_A", Phases=1, Bus=["primarybus.1.2", "secbus.1.2"]
    )

    result = writer._expand_delta_regulator_autotransformer(model, model_map, _equipment_map())

    assert result is not None
    model_maps, equipment_maps, phase_to_xfmr, skip_controllers = result
    assert skip_controllers is False
    assert phase_to_xfmr == {}  # default controller_xfmr_name = model.name already resolves

    assert len(model_maps) == 2
    xfmr_out, jumper_out = model_maps

    # Winding 1 keeps the real delta pair; winding 2 moves off the primary
    # bus entirely onto the secondary bus's own temporary node "4" (own
    # terminal "1" + 3, per Writer._DELTA_REGULATOR_AUX_NODE).
    assert xfmr_out.opendss_dict["Bus"] == ["secbus.1.2", "secbus.1.4"]

    assert jumper_out.opendss_dict["Name"] == "NY1_A_jumper"
    assert jumper_out.opendss_dict["Bus1"] == "primarybus.1"
    assert jumper_out.opendss_dict["Bus2"] == "secbus.4"
    assert jumper_out.opendss_dict["Z"] == _JUMPER_Z
    assert jumper_out.altdss_name == "Reactor_ZRcurveLcurve"
    assert jumper_out.altdss_composition_name == "Reactor"
    assert jumper_out.opendss_file == "Transformers.dss"

    assert len(equipment_maps) == 1
    eq = equipment_maps[0].opendss_dict
    # half_range = max(1.1-1, 1-0.9) = 0.10 → winding 2 rated at 10% of the
    # real line voltage, matching the 4.8kV/0.48kV split verified against
    # a real feeder's own converted TransformerCodes.dss.
    assert eq["kV"] == [4.8, pytest.approx(0.48)]
    assert eq["kVA"] == [762.0, 762.0]  # unchanged — verified against a real feeder
    assert eq["MaxTap"] == [1.1, 1.0]
    assert eq["MinTap"] == [0.9, -1.0]
    assert eq["Tap"] == [1.0, 0.0]


def test_active_phase_b_uses_its_own_terminal_and_aux_node(writer: Writer):
    # Phase B's delta pair is ".2.3" (DELTA_PHASE_PAIR_TERMINALS) — own
    # terminal 2, aux node 5.
    model = _regulator("NY1_B", "NY1_B_B")
    model_map = _mapper_like(
        Name="NY1_B", Phases=1, Bus=["primarybus.2.3", "secbus.2.3"]
    )

    model_maps, _, _, skip_controllers = writer._expand_delta_regulator_autotransformer(
        model, model_map, _equipment_map()
    )

    assert skip_controllers is False
    xfmr_out, jumper_out = model_maps
    assert xfmr_out.opendss_dict["Bus"] == ["secbus.2.3", "secbus.2.5"]
    assert jumper_out.opendss_dict["Bus1"] == "primarybus.2"
    assert jumper_out.opendss_dict["Bus2"] == "secbus.5"


# ─── inactive phase → bypass only, no Transformer/equipment/controller ─────


def test_inactive_delta_phase_becomes_bypass_only(writer: Writer):
    model = _regulator("NY1_B", "NY1_B_B_DISABLED")  # CYME PhaseON marker
    model_map = _mapper_like(
        Name="NY1_B", Phases=1, Bus=["primarybus.2.3", "secbus.2.3"]
    )

    result = writer._expand_delta_regulator_autotransformer(model, model_map, _equipment_map())

    assert result is not None
    model_maps, equipment_maps, phase_to_xfmr, skip_controllers = result

    # No Transformer/XfmrCode for a phase CYME never taps, and nothing for
    # a RegControl to attach to — the caller must skip writing one.
    assert skip_controllers is True
    assert equipment_maps == []
    assert len(model_maps) == 1

    bypass_out = model_maps[0]
    assert bypass_out.opendss_dict["Name"] == "NY1_B_bypass"
    assert bypass_out.opendss_dict["Bus1"] == "primarybus.2"
    assert bypass_out.opendss_dict["Bus2"] == "secbus.2"  # straight through, no aux node
    assert bypass_out.opendss_dict["Z"] == _JUMPER_Z


def test_regulator_with_no_controllers_at_all_is_treated_as_inactive(writer: Writer):
    model = _regulator("NY1_C", controller_name=None)
    model_map = _mapper_like(
        Name="NY1_C", Phases=1, Bus=["primarybus.3.1", "secbus.3.1"]
    )

    _, _, _, skip_controllers = writer._expand_delta_regulator_autotransformer(
        model, model_map, _equipment_map()
    )
    assert skip_controllers is True


# ─── not this driver's autotransformer case → untouched (None) ─────────────


def test_wye_regulator_is_untouched(writer: Writer):
    # A wye-connected regulator's Bus carries a single terminal, not a pair.
    model = _regulator("NY2_A", "NY2_A_A")
    model_map = _mapper_like(Name="NY2_A", Phases=1, Bus=["primarybus.1", "secbus.1"])

    assert writer._expand_delta_regulator_autotransformer(model, model_map, _equipment_map()) is None


def test_non_regulator_transformer_is_untouched(writer: Writer):
    model = DistributionTransformer.model_construct(name="XFM1", buses=[], winding_phases=[])
    model_map = _mapper_like(Name="XFM1", Phases=1, Bus=["primarybus.1.2", "secbus.1.2"])

    assert writer._expand_delta_regulator_autotransformer(model, model_map, _equipment_map()) is None


def test_three_phase_regulator_is_untouched(writer: Writer):
    # Guards against ever mistaking a genuine 3-phase winding (Phases=3, a
    # full ".1.2.3" bus) for a single delta phase pair.
    model = _regulator("NY3", "NY3_A")
    model_map = _mapper_like(Name="NY3", Phases=3, Bus=["primarybus.1.2.3", "secbus.1.2.3"])

    assert writer._expand_delta_regulator_autotransformer(model, model_map, _equipment_map()) is None
