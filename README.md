# Open Grid Harbor

Convert CYME distribution models to OpenDSS and run a snapshot power flow on the result.

[![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](LICENSE)
![Python 3.11-3.13](https://img.shields.io/badge/python-3.11--3.13-blue.svg)

- **Convert** CYME ASCII exports to a ready-to-run OpenDSS model
- **Check** the converted model against its CYME source
- **Solve** it, or any other OpenDSS model, and get voltages, flows, losses and topology warnings in Excel

You do not need OpenDSS installed; the engine comes with the Python packages. You need CYME only to export your model.

## Install

Works on Windows 10/11 (64-bit), macOS 14 or newer on Apple Silicon, macOS 13 or newer on Intel, and Linux. You do not need to install Python yourself: [uv](https://docs.astral.sh/uv/) downloads it if needed.

**1. Install uv and Git**

Windows (PowerShell):

```powershell
winget install --id=astral-sh.uv -e
winget install --id=Git.Git -e
```

Mac (Terminal):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
xcode-select --install      # installs Git; says so if you already have it
```

**Close the terminal and open a new one** (restart VS Code if you use its terminal), otherwise `uv` is not found. `uv --version` should print a version number.

**2. Download the project and install its packages** (same on Windows and Mac)

```bash
git clone https://github.com/ansari273/open_grid_harbor
cd open_grid_harbor
uv sync
```

**3. Check that it works** with a small example from the repository:

```bash
uv run python main.py -i tests/data/cyme_models/13_node -o output
```

It should end with `Succeeded: 1` and `OK   13_node`. The results are in `output/13_node_dss/`.

To update later, run `git pull` and then `uv sync`.

## Run main.py

Run these from the `open_grid_harbor` folder. They are the same on Windows and Mac; `uv run` uses the right Python, so there is nothing to activate.

| What you want | Command |
|---|---|
| Everything: convert, validate, power flow | `uv run python main.py -i my_models -o output` |
| Convert and validate, no power flow | `uv run python main.py -i my_models -o output --no-powerflow` |
| Convert and power flow, no validation | `uv run python main.py -i my_models -o output --no-validate` |
| Convert only | `uv run python main.py -i my_models -o output --no-validate --no-powerflow` |
| Power flow only, on an existing OpenDSS model | `uv run python main.py --powerflow-only -i output/my_feeder_dss` |
| All eight CYME examples (takes a few minutes) | `uv run python main.py` |
| List the options | `uv run python main.py --help` |

| Option | Effect |
|---|---|
| `-i`, `--input-root` | One model folder, or a folder containing several (default: the CYME examples) |
| `-o`, `--output-root` | Where results are written (default: `output` in the project folder) |
| `--no-validate` | Skip the check against the CYME source |
| `--no-powerflow` | Skip the power flow |
| `--powerflow-only` | Skip conversion and solve existing OpenDSS models |
| `--log-file` | Log file path (default: `conversion.log` in the output folder) |

Put quotes around paths that contain spaces:

```powershell
uv run python main.py -i "C:\Users\me\My Models\my_feeder" -o output
```

```bash
uv run python main.py -i "/Users/me/My Models/my_feeder" -o output
```

### Your own CYME model

Export it from CYME as ASCII text files and put the three files in one folder per model:

```
my_models/
└── my_feeder/
    ├── Network.txt
    ├── Equipment.txt
    └── Load.txt        (Loads.txt also works; upper/lower case does not matter)
```

`-i` can be `my_models/my_feeder` (one model) or `my_models` (every model directly inside it). Models nested deeper are not converted; the log names the folders it skipped. Each model's results go to `output/<model folder name>_dss/`.

### Power flow on an existing OpenDSS model

`--powerflow-only` needs no CYME files. Point `-i` at a folder containing `Master.dss`, or at a folder of such folders. Results are written **next to each `Master.dss`**, not to `-o`, which receives only the log.

### If something goes wrong

| Message | Fix |
|---|---|
| `uv` is not recognized / command not found | Close the terminal (and VS Code) and open it again |
| `No CYME model found` | `-i` must be a folder with `Network.txt`, or the folder directly above it |
| `input root does not exist` | Check the path, and put quotes around it if it contains spaces |
| `Importing the numpy C-extensions failed` | `.venv` mixes Python versions: delete the `.venv` folder and run `uv sync` |

<details>
<summary>Install without uv (instead of <code>uv sync</code>, not after it)</summary>

You need Python 3.11, 3.12 or 3.13 (not 3.14); the commands below use 3.12. `--clear` empties an existing `.venv` instead of mixing Python versions.

Windows:

```powershell
py -3.12 -m venv --clear .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python main.py -i tests/data/cyme_models/13_node -o output
```

Mac or Linux:

```bash
python3.12 -m venv --clear .venv
.venv/bin/python -m pip install -e .
.venv/bin/python main.py -i tests/data/cyme_models/13_node -o output
```

</details>

<details>
<summary>Install only the command, without downloading the project</summary>

```bash
uv tool install --python 3.12 git+https://github.com/ansari273/open_grid_harbor
open_grid_harbor run -i my_models -o output
```

`open_grid_harbor run` takes the same options as `main.py`, except that `-i` is required and `-o` defaults to `output` in the current folder. If the command is not found, run `uv tool update-shell` and open a new terminal. To update, run `uv tool upgrade open_grid_harbor`.

</details>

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
uv run --extra dev pytest tests/test_examples -v    # examples only
uv run --extra dev pytest                           # everything
```

The example models and where they come from are listed in [tests/data/README.md](tests/data/README.md).

## Other formats

Readers and writers for OpenDSS and CIM (IEC 61968-13) are also included:

```bash
uv run open_grid_harbor convert --reader cim_iec_61968_13 --writer opendss --input model.xml --output output
uv run open_grid_harbor list-readers
uv run open_grid_harbor list-writers
```

For CYME models use `main.py`: it writes one combined model and also runs the checks and the power flow. The `convert` command writes a sub-folder per substation and feeder.

## Known limitations

"Converged" means OpenDSS found a solution, not that the converted model is right. Check voltages and source power against CYME before relying on the results.

- **Center-tapped loads** whose kW is given only in the `LoadValue1N1`-style columns of `[CUSTOMER LOADS]` are skipped.
- **Files containing both a transmission source and feeder head sources** are converted with all sources connected in parallel, which causes large circulating power.
- **The SMART-DS examples (`SFO_P*`) have both problems**, and also list their 230 kV source voltage as line-to-line where line-to-neutral is expected. Use them as conversion examples; their power-flow results are not meaningful.

## License

[BSD 3-Clause](LICENSE): free to use, change and redistribute, including commercially, as long as the copyright notices are kept.

## Acknowledgments

The readers and writers are derived from [DiTTo](https://github.com/NLR-Distribution-Suite/ditto) (Copyright (c) 2018, Alliance for Energy Innovation, LLC). Models are represented with [Grid-Data-Models](https://github.com/NLR-Distribution-Suite/grid-data-models) and solved with [OpenDSS](https://www.epri.com/pages/sa/opendss) through [AltDSS](https://github.com/dss-extensions/AltDSS-Python).

## Contact

Meisam Ansari, [ansari.meisam@gmail.com](mailto:ansari.meisam@gmail.com)
