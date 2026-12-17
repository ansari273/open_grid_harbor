import shutil
from pathlib import Path

import pytest
from loguru import logger
from typer.testing import CliRunner

from open_grid_harbor import cli


def test_list_readers():
    runner = CliRunner()
    result = runner.invoke(cli.app, ["list-readers"])
    assert result.exit_code == 0
    output = result.stdout.strip().splitlines()
    # repo provides these readers
    assert "opendss" in output
    assert "cim_iec_61968_13" in output


def test_list_writers():
    runner = CliRunner()
    result = runner.invoke(cli.app, ["list-writers"])
    assert result.exit_code == 0
    output = result.stdout
    assert "opendss" in output
    assert "cim_iec_61968_13" in output


@pytest.fixture
def close_logs():
    """`run` adds log sinks; close them so the temporary folder can be deleted."""
    yield
    logger.remove()


def test_run_converts_and_solves(tmp_path, close_logs):
    model = Path(__file__).parent / "data" / "cyme_models" / "4_node"
    shutil.copytree(model, tmp_path / "in" / "4_node")

    result = CliRunner().invoke(
        cli.app, ["run", "-i", str(tmp_path / "in"), "-o", str(tmp_path / "out")]
    )

    assert result.exit_code == 0
    assert (tmp_path / "out" / "conversion.log").exists()
    assert (tmp_path / "out" / "4_node_dss" / "power_flow_results.xlsx").exists()


def test_run_options_skip_validation_and_powerflow(tmp_path, close_logs):
    model = Path(__file__).parent / "data" / "cyme_models" / "4_node"
    shutil.copytree(model, tmp_path / "in" / "4_node")

    result = CliRunner().invoke(
        cli.app,
        ["run", "-i", str(tmp_path / "in"), "-o", str(tmp_path / "out"),
         "--no-validate", "--no-powerflow"],
    )

    assert result.exit_code == 0
    output = tmp_path / "out" / "4_node_dss"
    assert (output / "Master.dss").exists()
    assert not (output / "validation_report.txt").exists()
    assert not (output / "power_flow_results.xlsx").exists()


def test_run_fails_when_the_input_folder_is_missing(tmp_path):
    result = CliRunner().invoke(cli.app, ["run", "-i", str(tmp_path / "missing")])
    assert result.exit_code == 1


def test_convert_missing_args():
    runner = CliRunner()
    # calling convert without required options should fail
    result = runner.invoke(cli.app, ["convert"])
    assert result.exit_code != 0
