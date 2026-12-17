"""Regression tests for the primary-source naming bug: OpenDSS hardcodes the
implicit Vsource that `New Circuit` creates to always be named literally
"source", never the real source's own name — so in a model with several
independent voltage sources (e.g. several CYME [SOURCE EQUIVALENT] entries),
the one promoted to `New Circuit` (writers/opendss/write.py's
primary_source_name) used to show up everywhere downstream (asset inventory,
per-circuit summary/voltage/power results' "circuit_id" grouping, the
graph's source-node labeling) as "source" instead of its real name, while
every other source kept its real name — exactly the reported symptom
("the first converted circuit from cyme always names source ... the rest
are good").

_format_vsource_string's fix: disable the nameless implicit "source" Vsource
right after `New Circuit` and re-declare the exact same source as its own,
properly named `New Vsource` element — see that function's own docstring in
writers/opendss/write.py for the full rationale.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from gdm.distribution import DistributionSystem
from gdm.distribution.components import DistributionVoltageSource
from infrasys.quantities import Voltage

from open_grid_harbor.pipeline import run_powerflow_pipeline
from open_grid_harbor.writers.opendss.write import Writer, _format_vsource_string


# ─── unit-level: _format_vsource_string itself ─────────────────────────────


def test_format_vsource_string_disables_the_implicit_source_and_readds_it_by_name():
    dss_string = (
        "new Vsource.st_mat Bus1=st_mat.1.2.3 BasekV=230.0 pu=1.02 Angle=0.0 "
        "Phases=3 Z1=[1e-05, 1e-05] Z0=[1e-05, 1e-05] Enabled=True\n"
    )

    result = _format_vsource_string(dss_string)

    lines = [line for line in result.splitlines() if line.strip()]
    assert "Clear" in lines
    assert any(line.startswith("New Circuit.st_mat ") for line in lines)
    assert "Edit Vsource.source Enabled=No" in lines
    # The real source is re-declared under its own name, enabled, with the
    # same electrical parameters as the New Circuit line above it.
    vsource_lines = [line for line in lines if line.lower().startswith("new vsource.st_mat")]
    assert len(vsource_lines) == 1
    assert "Enabled=True" in vsource_lines[0]
    assert "BasekV=230.0" in vsource_lines[0]
    assert "pu=1.02" in vsource_lines[0]

    # The disable command comes after the New Circuit line but before the
    # real re-declaration — order matters for a sequential DSS script.
    disable_index = lines.index("Edit Vsource.source Enabled=No")
    circuit_index = next(i for i, line in enumerate(lines) if line.startswith("New Circuit."))
    vsource_index = lines.index(vsource_lines[0])
    assert circuit_index < disable_index < vsource_index


def test_format_vsource_string_leaves_a_source_already_named_source_alone():
    """Regression test for a real failure this fix introduced and then had
    to guard against: a source whose own real name is already literally
    "source" — e.g. reading back a project this same writer (or an older
    version of it) already produced, where the promoted source's engine
    name round-trips as "source" (readers/opendss/components/sources.py).
    Disabling the implicit source and then re-declaring `New Vsource.source`
    would collide with it — OpenDSS raised "(#266) Duplicate new element
    definition: Vsource.source. Element being redefined." — confirmed
    directly via tests/test_opendss/test_roundtrip_conversion.py's
    DSS_MODEL0 fixture before this guard existed.
    """
    dss_string = (
        "new Vsource.source Bus1=st_mat.1.2.3 BasekV=230.0 pu=1.02 Angle=0.0 "
        "Phases=3 Z1=[1e-05, 1e-05] Z0=[1e-05, 1e-05] Enabled=True\n"
    )

    result = _format_vsource_string(dss_string)

    assert "Edit Vsource.source Enabled=No" not in result
    assert result.lower().count("new vsource.source") == 0
    assert "New Circuit.source " in result


# ─── integration: Writer output for a real multi-source system ────────────


def _make_voltage_source(name: str, bus_name: str, rated_kv: float) -> DistributionVoltageSource:
    template = DistributionVoltageSource.example()
    bus = template.bus.model_copy(update={"name": bus_name, "rated_voltage": Voltage(rated_kv, "kilovolt")})
    return template.model_copy(update={"name": name, "bus": bus})


@pytest.fixture
def multi_source_system() -> DistributionSystem:
    """Two independent voltage sources at different bus voltages — mirrors a
    CYME model with a real subtransmission source plus a lower-voltage
    boundary/tie source (see write()'s own primary_source_name selection:
    the higher rated-bus-voltage source, "primary_source" here, is always
    the one promoted to `New Circuit`).
    """
    system = DistributionSystem(name="multi-source test", auto_add_composed_components=True)
    system.add_component(_make_voltage_source("primary_source", "primary_bus", 69.0))
    system.add_component(_make_voltage_source("secondary_source", "secondary_bus", 12.47))
    return system


def _write(system: DistributionSystem, tmp_path: Path) -> str:
    Writer(system).write(output_path=tmp_path, separate_substations=False, separate_feeders=False)
    return (tmp_path / "Master.dss").read_text(encoding="utf-8")


def test_writer_promotes_the_higher_voltage_source_and_keeps_its_real_name(
    multi_source_system, tmp_path
):
    master = _write(multi_source_system, tmp_path)

    assert "New Circuit.primary_source " in master
    assert "Edit Vsource.source Enabled=No" in master
    assert "new Vsource.primary_source " in master
    # The non-promoted source is untouched — a plain, always-real-named Vsource.
    assert "new Vsource.secondary_source " in master
    # Never a `New Vsource.source` element created directly (as opposed to
    # `Edit Vsource.source ...`, disabling the one `New Circuit` itself
    # implicitly created).
    assert "new vsource.source " not in master.lower()


def test_writer_output_compiles_and_solves_with_both_sources_correctly_named(
    multi_source_system, tmp_path
):
    """End-to-end regression test for the actual reported bug: after a real
    OpenDSS solve, every source's circuit_id (open_grid_harbor.powerflow's
    per-circuit results grouping) must be its own real name — never the
    literal string "source" for the promoted one.
    """
    Writer(multi_source_system).write(
        output_path=tmp_path, separate_substations=False, separate_feeders=False
    )

    result = run_powerflow_pipeline(tmp_path)

    assert result.converged is True
    assert result.solve_error is None

    circuit_ids = {row["circuit_id"] for row in result.summary_rows}
    assert circuit_ids == {"primary_source", "secondary_source"}
    assert "source" not in circuit_ids

    voltage_circuit_by_bus = {row["Bus"]: row["circuit_id"] for row in result.voltage_rows}
    assert voltage_circuit_by_bus["primary_bus"] == "primary_source"
    assert voltage_circuit_by_bus["secondary_bus"] == "secondary_source"

    # The disabled placeholder Vsource.source (see _format_vsource_string)
    # must not surface as a phantom "Disconnected" Source row alongside the
    # real, enabled one at the same bus.
    source_assets = [row["Asset"] for row in result.inventory_rows if row["Type"] == "Source"]
    assert sorted(source_assets) == ["primary_source", "secondary_source"]
