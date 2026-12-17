"""Tests for the dss_validator.py carve-outs needed for
Writer._expand_delta_regulator_autotransformer's output (see
tests/test_opendss/test_delta_regulator_autotransformer.py for the writer
side): a regulator's active-phase Transformer now has a temporary node
(4/5/6, never a real phase) on its series winding instead of a second real
bus, and an inactive phase carries no Transformer at all — just a plain
Reactor. Without these carve-outs, rule PHASE and rule 2i both mistake that
for a data gap (see the false positives this replaced, still described in
_check_phase_consistency's and _check_delta_secondary_phases' docstrings).

Verified end to end against a real feeder separately
(conversion verdict PASS, 0 issues, after these carve-outs — FAIL/6 issues
before them); these are focused unit tests for the carve-out logic itself,
using _parse_dss_object directly on literal DSS text rather than a full
conversion, plus one regression case per rule confirming a *genuine* data
gap (no temporary node, no covering Reactor) still gets flagged.
"""

from __future__ import annotations

from open_grid_harbor.validation.dss_validator import (
    _check_delta_secondary_phases,
    _check_phase_consistency,
    _parse_dss_object,
)

_CODE = {"conns": "delta, delta"}


def _xfmr(text: str) -> dict:
    obj = _parse_dss_object(text)
    assert obj is not None
    return obj


# ─── rule PHASE ──────────────────────────────────────────────────────────


def test_phase_consistency_allows_autotransformer_series_winding():
    # Winding 2's terminals are [1, 4]: its own real phase (matching the
    # primary's) plus the temporary node — exactly what
    # _expand_delta_regulator_autotransformer's active-phase case writes.
    xf = _xfmr(
        "new Transformer.NY1_A Phases=1 Windings=2 "
        "Buses=(secbus.1.2, secbus.1.4) XfmrCode=CODE1"
    )
    issues = _check_phase_consistency([xf], {"CODE1": _CODE})
    assert issues == []


def test_phase_consistency_still_flags_a_genuine_missing_phase():
    # Only one real terminal and *no* temporary node at all on winding 2 —
    # a real data gap, not the autotransformer construct — must still be
    # flagged.
    xf = _xfmr(
        "new Transformer.BADREG Phases=1 Windings=2 "
        "Buses=(primarybus.1.2, secbus.1) XfmrCode=CODE1"
    )
    issues = _check_phase_consistency([xf], {"CODE1": _CODE})
    assert len(issues) == 1
    assert issues[0].rule == "PHASE"
    assert issues[0].asset == "BADREG"


def test_phase_consistency_flags_when_series_winding_terminal_is_a_different_phase():
    # Winding 2's real terminal (2) doesn't match the primary's (1) — even
    # with a temporary node (5) present, this isn't the autotransformer
    # pattern (which always reuses the *same* real terminal as the
    # primary), so it must still be flagged as a genuine mismatch.
    xf = _xfmr(
        "new Transformer.MISMATCHED Phases=1 Windings=2 "
        "Buses=(primarybus.1.2, secbus.2.5) XfmrCode=CODE1"
    )
    issues = _check_phase_consistency([xf], {"CODE1": _CODE})
    assert len(issues) == 1
    assert issues[0].rule == "PHASE"


# ─── rule 2i ─────────────────────────────────────────────────────────────


def test_delta_secondary_phases_reactor_covers_missing_phase():
    # NY1_A's own winding only carries phase A (plus its temporary node) —
    # B and C are only reachable through the two bypass Reactors
    # _expand_delta_regulator_autotransformer wrote alongside it.
    xf = _xfmr(
        "new Transformer.NY1_A Phases=1 Windings=2 "
        "Buses=(primarybus.1.2, secbus.1.4) XfmrCode=CODE1"
    )
    bypass_b = _xfmr(
        "new Reactor.NY1_B_bypass Bus1=primarybus.2 Bus2=secbus.2 Phases=1 Z=[0.0, 0.0001]"
    )
    bypass_c = _xfmr(
        "new Reactor.NY1_C_bypass Bus1=primarybus.3 Bus2=secbus.3 Phases=1 Z=[0.0, 0.0001]"
    )

    section_id_map = {
        "SEC1": {"ToNodeID": "secbus"},  # NY1's own section; secondary = ToNodeID
        "SEC2": {"FromNodeID": "secbus", "Phase": "ABC"},  # requires all 3 phases downstream
    }
    device_to_section = {"NY1": "SEC1"}

    issues = _check_delta_secondary_phases(
        [xf], {"CODE1": _CODE}, section_id_map, device_to_section,
        reactors=[bypass_b, bypass_c],
    )
    assert issues == []


def test_delta_secondary_phases_still_flags_a_genuinely_missing_phase():
    # Same transformer as above, but *no* bypass Reactors this time — B and
    # C really are unaccounted for, so this must still be flagged.
    xf = _xfmr(
        "new Transformer.NY1_A Phases=1 Windings=2 "
        "Buses=(primarybus.1.2, secbus.1.4) XfmrCode=CODE1"
    )
    section_id_map = {
        "SEC1": {"ToNodeID": "secbus"},
        "SEC2": {"FromNodeID": "secbus", "Phase": "ABC"},
    }
    device_to_section = {"NY1": "SEC1"}

    issues = _check_delta_secondary_phases(
        [xf], {"CODE1": _CODE}, section_id_map, device_to_section, reactors=[],
    )
    assert len(issues) == 1
    assert issues[0].rule == "2i"


def test_delta_secondary_phases_defaults_reactors_to_empty_without_regressing():
    # The reactors parameter is optional (call sites predating this feature
    # don't pass one) — must behave exactly like the "no reactors" case
    # above, not crash.
    xf = _xfmr(
        "new Transformer.NY1_A Phases=1 Windings=2 "
        "Buses=(primarybus.1.2, secbus.1.4) XfmrCode=CODE1"
    )
    section_id_map = {
        "SEC1": {"ToNodeID": "secbus"},
        "SEC2": {"FromNodeID": "secbus", "Phase": "ABC"},
    }
    device_to_section = {"NY1": "SEC1"}

    issues = _check_delta_secondary_phases(
        [xf], {"CODE1": _CODE}, section_id_map, device_to_section,
    )
    assert len(issues) == 1
    assert issues[0].rule == "2i"
