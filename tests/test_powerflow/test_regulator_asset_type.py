"""Tests for the powerflow_results.csv asset_type correction helpers:
regulator_transformer_names and line_device_types.

OpenDSS has no native "regulator", "fuse", "recloser", or "switch" object —
a CYME voltage regulator is written as a plain Transformer plus a RegControl
referencing it, and a CYME fuse/recloser/switch is written as a plain
`Line ... Switch=True` (writers/opendss/components/*). This is what lets
powerflow_results.csv report the true asset_type (Regulator/Fuse/Recloser/
Switch) instead of the generic OpenDSS class name (Transformer/Line) for
those rows — verified end to end against a real feeder:
32 "Transformers checked" split into 7 Regulator + 25 Transformer rows, and
126/26/1 Fuse/Switch/Recloser rows exactly matching the validation report's
"Fuses/Switches/Reclosers checked" counts.

Uses a tiny, un-solved, in-memory altdss circuit (no Master.dss fixture, no
Solve needed) since regulator_transformer_names only reads compiled
RegControl/Transformer objects, not solved values. line_device_types reads
plain text files, no altdss involved at all.
"""

from __future__ import annotations

from pathlib import Path

from altdss import altdss

from open_grid_harbor.powerflow import line_device_types, regulator_transformer_names


def _compile_test_circuit():
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=4.8 pu=1.0 phases=1 bus1=sourcebus")
    pf(
        "New Transformer.PlainXfmr Phases=1 Windings=2 "
        "Buses=(sourcebus.1, bus2.1) kVs=[4.8,2.4] kVAs=[100,100]"
    )
    pf(
        "New Transformer.RegXfmr Phases=1 Windings=2 "
        "Buses=(sourcebus.1, bus3.1) kVs=[4.8,4.8] kVAs=[76.2,76.2]"
    )
    pf("New RegControl.RegCtrl Transformer=RegXfmr Winding=2")
    return pf


def test_regulator_transformer_names_includes_only_the_regcontrolled_transformer():
    pf = _compile_test_circuit()

    names = regulator_transformer_names(pf)

    assert names == {"regxfmr"}
    assert "plainxfmr" not in names


def test_regulator_transformer_names_empty_when_no_regcontrols():
    pf = altdss.NewContext()
    pf("Clear")
    pf("New Circuit.test basekv=4.8 pu=1.0 phases=1 bus1=sourcebus")
    pf(
        "New Transformer.PlainXfmr Phases=1 Windings=2 "
        "Buses=(sourcebus.1, bus2.1) kVs=[4.8,2.4] kVAs=[100,100]"
    )

    assert regulator_transformer_names(pf) == set()


def test_line_device_types_reads_fuse_recloser_switch_from_their_own_files(tmp_path: Path):
    (tmp_path / "Fuses.dss").write_text(
        'new Line.DEV1014 Switch=True Bus1=a.1 Bus2=b.1 LineCode=X Length=0.001 Phases=1\n',
        encoding="utf-8",
    )
    (tmp_path / "Reclosers.dss").write_text(
        'new Line.DEV1015_96793 Switch=True Bus1=c.1.2.3 Bus2=d.1.2.3 LineCode=Y Length=0.001 Phases=3\n',
        encoding="utf-8",
    )
    (tmp_path / "Switches.dss").write_text(
        "new Line.SomeSwitch Switch=True Bus1=e.1 Bus2=f.1 LineCode=Z Length=0.001 Phases=1\n",
        encoding="utf-8",
    )
    # A plain line/cable, same Switch=True-free shape as the real Lines.dss —
    # never appears in any of the three device files, so it's absent from
    # the returned mapping entirely (caller falls back to the OpenDSS class
    # name, "Line", for anything with no entry).
    (tmp_path / "Lines.dss").write_text(
        "new Line.PlainCable Bus1=g.1 Bus2=h.1 LineCode=W Length=100 Phases=1\n",
        encoding="utf-8",
    )

    device_types = line_device_types(tmp_path)

    assert device_types == {
        "dev1014": "Fuse",
        "dev1015_96793": "Recloser",
        "someswitch": "Switch",
    }
    assert "plaincable" not in device_types


def test_line_device_types_empty_when_no_device_files_exist(tmp_path: Path):
    assert line_device_types(tmp_path) == {}
