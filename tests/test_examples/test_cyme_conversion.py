"""Examples: convert a CYME model to OpenDSS.

A CYME model is a folder holding three ASCII exports: Network.txt,
Equipment.txt and Load.txt (or Loads.txt). Swap in your own folder to convert
your own model.

Run only these examples with:  pytest tests/test_examples -v
"""

from pathlib import Path

import pytest
from altdss import altdss
from typer.testing import CliRunner

from open_grid_harbor import batch, cli
from open_grid_harbor.pipeline import convert_one, validate_conversion_one

CYME_MODELS = Path(__file__).resolve().parents[1] / "data" / "cyme_models"


def _compile(dss_folder: Path):
    engine = altdss.NewContext()
    engine(f'Redirect "{dss_folder / "Master.dss"}"')
    return engine


# model folder -> (buses, loads, transformers) expected in the OpenDSS model
IEEE_MODELS = {
    "4_node": (5, 3, 1),
    "13_node": (25, 17, 4),
    "ieee_123_node": (222, 95, 10),
}


@pytest.mark.parametrize("model", IEEE_MODELS)
def test_convert_one_cyme_model(model, tmp_path):
    """The shortest way to convert a model from Python."""
    convert_one(CYME_MODELS / model, tmp_path)

    engine = _compile(tmp_path)
    found = (len(engine.BusNames()), len(list(engine.Load)), len(list(engine.Transformer)))
    assert found == IEEE_MODELS[model]


def test_validate_a_conversion(tmp_path):
    """Compare the OpenDSS output with its CYME source and save a report."""
    source = CYME_MODELS / "4_node"
    convert_one(source, tmp_path)

    result = validate_conversion_one(source, tmp_path)

    assert result.verdict == "PASS"
    assert (tmp_path / "validation_report.txt").exists()


@pytest.mark.parametrize("model", ["SFO_P35U", "SFO_P4U", "SFO_P5R", "SFO_P4R", "SFO_P3R"])
def test_convert_smart_ds_model(model, tmp_path):
    """Larger models (70 to 12,000 buses, lower-case file names, many feeders).

    Conversion only: see "Known limitations" in README.md before using
    power-flow results from these models.
    """
    convert_one(CYME_MODELS / model, tmp_path)

    engine = _compile(tmp_path)
    assert len(engine.BusNames()) > 50
    assert len(list(engine.Transformer)) > 0
    assert len(list(engine.Vsource)) > 1


def test_convert_a_folder_of_models(tmp_path):
    """Same as: open_grid_harbor run -i <folder of CYME models> -o <output folder>"""
    source = tmp_path / "cyme"
    for model in ("4_node", "13_node"):
        (source / model).mkdir(parents=True)
        for file in (CYME_MODELS / model).iterdir():
            (source / model / file.name).write_bytes(file.read_bytes())

    failures = batch.run(source, tmp_path / "out")

    assert failures == 0
    for model in ("4_node", "13_node"):
        output = tmp_path / "out" / f"{model}_dss"
        assert (output / "Master.dss").exists()
        assert (output / "power_flow_results.xlsx").exists()
        assert (output / "run_log.txt").exists()


def test_convert_with_the_cli(tmp_path):
    """Same as: open_grid_harbor convert --reader cyme --writer opendss ...

    Unlike `run`, this command writes one sub-folder per substation/feeder.
    """
    result = CliRunner().invoke(
        cli.app,
        ["convert", "--reader", "cyme", "--writer", "opendss",
         "--input", str(CYME_MODELS / "4_node"), "--output", str(tmp_path)],
    )

    assert result.exit_code == 0
    assert list(tmp_path.rglob("Master.dss"))
