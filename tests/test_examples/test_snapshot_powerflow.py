"""Examples: run a snapshot power flow and read the results.

run_powerflow_pipeline() solves <folder>/Master.dss once. It writes
power_flow_results.xlsx, warnings.xlsx, asset_inventory.xlsx and a text report
into that folder, and returns the same rows to Python.

Run only these examples with:  pytest tests/test_examples -v
"""

import shutil
from pathlib import Path

import pytest

from open_grid_harbor import batch
from open_grid_harbor.pipeline import convert_one, run_powerflow_pipeline

DATA = Path(__file__).resolve().parents[1] / "data"
CYME_MODELS = DATA / "cyme_models"
OPENDSS_MODELS = DATA / "opendss_circuit_models"


def _source_kw(result) -> float:
    """Total kW delivered by every source (OpenDSS reports it as negative)."""
    return -sum(
        row[f"grid_total_active_power_p{phase}"] or 0
        for row in result.summary_rows
        for phase in (1, 2, 3)
    )


# model -> expected source kW and lowest bus voltage (pu)
@pytest.mark.parametrize(
    "model, source_kw, min_vpu",
    [("4_node", 5923, 0.827), ("13_node", 3500, 0.868), ("ieee_123_node", 3612, 0.940)],
)
def test_convert_cyme_then_run_powerflow(model, source_kw, min_vpu, tmp_path):
    """The full workflow: CYME files in, power-flow results out."""
    convert_one(CYME_MODELS / model, tmp_path)

    result = run_powerflow_pipeline(tmp_path)

    assert result.converged
    assert _source_kw(result) == pytest.approx(source_kw, rel=0.01)
    summary = result.summary_rows[0]
    assert summary["grid_vpu_min"] == pytest.approx(min_vpu, abs=0.005)
    assert summary["grid_vpu_max"] < 1.06


# model -> bus count
OPENDSS_EXAMPLES = {
    "ieee13": 16,
    "ieee34": 37,
    "ieee37": 39,
    "ieee123": 132,
    "P4U": 182,
    "ckt7": 1255,
    "SFO": 3522,
    "ckt24": 6058,
}


@pytest.mark.parametrize("model", OPENDSS_EXAMPLES)
def test_run_powerflow_on_an_opendss_model(model, tmp_path):
    """No CYME needed: any folder with a Master.dss can be solved."""
    folder = tmp_path / model
    shutil.copytree(OPENDSS_MODELS / model, folder)  # results are written next to Master.dss

    result = run_powerflow_pipeline(folder)

    assert result.converged
    summary = result.summary_rows[0]
    assert summary["bus_count"] == OPENDSS_EXAMPLES[model]
    assert 0.85 < summary["grid_vpu_min"] <= summary["grid_vpu_max"] < 1.1
    for name in ("power_flow_results.xlsx", "warnings.xlsx", "asset_inventory.xlsx"):
        assert (folder / name).exists()


def test_scale_all_loads(tmp_path):
    """load_mult re-solves the same model at a different loading level."""
    shutil.copytree(OPENDSS_MODELS / "ieee13", tmp_path, dirs_exist_ok=True)

    rated = run_powerflow_pipeline(tmp_path)
    half = run_powerflow_pipeline(tmp_path, load_mult=0.5)

    assert _source_kw(half) == pytest.approx(0.5 * _source_kw(rated), rel=0.1)


def test_powerflow_only_mode(tmp_path):
    """Same as: open_grid_harbor run --powerflow-only -i <folder with Master.dss>"""
    folder = tmp_path / "ieee37"
    shutil.copytree(OPENDSS_MODELS / "ieee37", folder)

    assert batch.run_powerflow_only(folder) == 0
    assert (folder / "power_flow_results.xlsx").exists()
