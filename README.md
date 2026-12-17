# Open Grid Harbor

Convert CYME distribution models to OpenDSS and run a snapshot power flow on the result.

[![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)

- **Convert** CYME ASCII exports to a ready-to-run OpenDSS model
- **Check** the converted model against its CYME source
- **Solve** it, or any other OpenDSS model, and get voltages, flows, losses and topology warnings in Excel

You do not need OpenDSS installed; the engine comes with the Python packages. You need CYME only to export your model.

## Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first. It also downloads Python if you do not have a suitable version.

### To use the tool (no clone needed)

```bash
uv tool install --python 3.12 git+https://github.com/ansari273/open_grid_harbor
```

This adds the `open_grid_harbor` command to your system. Installing from a Git URL requires [Git](https://git-scm.com/downloads). If the command is not found afterwards, run `uv tool update-shell` and open a new terminal.

To get the latest version later, run `uv tool upgrade open_grid_harbor`. To try it without installing:

```bash
uvx --python 3.12 --from git+https://github.com/ansari273/open_grid_harbor open_grid_harbor --help
```

### To work on the code, or run the examples and tests

```bash
git clone https://github.com/ansari273/open_grid_harbor
cd open_grid_harbor
uv sync --extra dev
```

`uv sync` creates `.venv` with the exact package versions recorded in `uv.lock`. (The install without a clone uses the newest compatible versions instead.) Put `uv run` in front of the commands below, for example `uv run open_grid_harbor --help`, or activate the environment:

```bash
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
```

To update later, run `git pull` and then `uv sync --extra dev`.

<details>
<summary>Without uv</summary>

```bash
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
```

</details>

## Try the examples

The example models are in the repository, so these need a clone. Convert one of the IEEE feeders and solve it:

```bash
mkdir my_models
cp -r tests/data/cyme_models/ieee_123_node my_models/
open_grid_harbor run -i my_models -o output
```

The results are in `output/ieee_123_node_dss/`.

To convert all eight CYME examples, which takes a few minutes, run `open_grid_harbor run -i tests/data/cyme_models`, or `python main.py` with no arguments.

## Convert your own CYME model

1. Export the model from CYME as ASCII text files.
2. Put the three files in one folder per circuit:

   ```
   my_models/
   └── my_feeder/
       ├── Network.txt
       ├── Equipment.txt
       └── Load.txt        (Loads.txt also works; upper/lower case does not matter)
   ```

3. Run `open_grid_harbor run -i my_models -o output`.

| Option | Effect |
|---|---|
| `-i`, `--input-root` | Folder containing the circuit folders (required) |
| `-o`, `--output-root` | Where results are written (default: `output` in the current folder) |
| `--no-validate` | Skip the check against the CYME source |
| `--no-powerflow` | Convert only |
| `--powerflow-only` | Skip conversion and solve existing OpenDSS models (below) |
| `--log-file` | Log file path (default: `conversion.log` in the output folder) |

## Run a power flow on an OpenDSS model

Point `-i` at a folder containing `Master.dss`, or at a folder of such folders. Results are written next to each `Master.dss`.

```bash
open_grid_harbor run --powerflow-only -i path/to/model
```

## Output files

| File | Contents |
|---|---|
| `Master.dss` and other `.dss` files | The OpenDSS model |
| `power_flow_results.xlsx` | Summary, bus voltages, branch flows, loads, generators |
| `warnings.xlsx` | Load mismatches, loops, isolated buses, phase problems |
| `asset_inventory.xlsx` | Ratings and settings of every asset |
| `validation_report.txt` | Conversion and power-flow checks |
| `powerflow_validation_report.txt` | Power-flow and topology checks only |
| `run_log.txt` | Full log |

## Use it from Python

To use it as a library in your own uv project, run `uv add git+https://github.com/ansari273/open_grid_harbor`.

```python
from pathlib import Path
from open_grid_harbor.pipeline import convert_one, run_powerflow_pipeline

output = Path("output/my_feeder")
output.mkdir(parents=True, exist_ok=True)

convert_one(Path("my_models/my_feeder"), output)
result = run_powerflow_pipeline(output)      # load_mult=0.5 solves at half load

print(result.converged)
print(result.summary_rows[0]["grid_vpu_min"])
```

More examples, written as short tests:

- [tests/test_examples/test_cyme_conversion.py](tests/test_examples/test_cyme_conversion.py)
- [tests/test_examples/test_snapshot_powerflow.py](tests/test_examples/test_snapshot_powerflow.py)

```bash
pytest tests/test_examples -v    # examples only
pytest                           # everything
```

The example models and where they come from are listed in [tests/data/README.md](tests/data/README.md).

## Other formats

Readers and writers for OpenDSS and CIM (IEC 61968-13) are also included:

```bash
open_grid_harbor convert --reader cim_iec_61968_13 --writer opendss --input model.xml --output output
open_grid_harbor list-readers
open_grid_harbor list-writers
```

For CYME models use `open_grid_harbor run`: it writes one combined model and also runs the checks and the power flow. The `convert` command writes a sub-folder per substation and feeder.

## Known limitations

"Converged" means OpenDSS found a solution, not that the converted model is right. Check voltages and source power against CYME before relying on the results.

- **Center-tapped loads** whose kW is given only in the `LoadValue1N1`-style columns of `[CUSTOMER LOADS]` are skipped.
- **Files containing both a transmission source and feeder head sources** are converted with all sources connected in parallel, which causes large circulating power.
- **The SMART-DS examples (`SFO_P*`) have both problems**, and also list their 230 kV source voltage as line-to-line where line-to-neutral is expected. Use them as conversion examples; their power-flow results are not meaningful.
- **Validation rule 2f** flags bus names ending in `_primary` or `_<number>_<number>`, so a conversion verdict of FAIL with only 2f issues can be a false alarm.

## License

[BSD 3-Clause](LICENSE): free to use, change and redistribute, including commercially, as long as the copyright notices are kept.

## Acknowledgments

The readers and writers are derived from [DiTTo](https://github.com/NLR-Distribution-Suite/ditto) (Copyright (c) 2018, Alliance for Energy Innovation, LLC). Models are represented with [Grid-Data-Models](https://github.com/NLR-Distribution-Suite/grid-data-models) and solved with [OpenDSS](https://www.epri.com/pages/sa/opendss) through [AltDSS](https://github.com/dss-extensions/AltDSS-Python).

## Contact

Meisam Ansari, [ansari.meisam@gmail.com](mailto:ansari.meisam@gmail.com)
