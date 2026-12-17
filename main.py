"""
CYME → OpenDSS conversion pipeline.

Wrapper for running from a clone of the repository: the same as
`open_grid_harbor run`, but with the bundled example models as the default
input. The implementation is in open_grid_harbor.batch.

Usage
-----
python main.py                           # convert all circuits in DEFAULT_INPUT_ROOT
python main.py -i /path/to/input         # custom input root
python main.py -i /path/to/in -o /out    # custom input and output roots
python main.py --no-validate             # skip post-conversion validation
python main.py --no-powerflow            # skip the power-flow solve and summary export

Each circuit sub-folder must contain: Network.txt, Equipment.txt, Load.txt
(or Loads.txt — some real CYME exports use the plural name; both are
accepted, tolerant of case either way — see resolve_source_file)

For every circuit the script:
  1. Reads the CYME ASCII files via CymeReader → infrasys DistributionSystem
  2. Writes OpenDSS files via Writer
  3. Validates conversion fidelity (transformer terminals, device naming,
     units, asset coverage, voltage source) via validate_conversion_one,
     saving validation_report.txt inside the output DSS folder, plus a
     validation_state.json sidecar
  4. Solves the converted model once and writes power-flow summary workbooks
     (power_flow_results.xlsx, warnings.xlsx, asset_inventory.xlsx) plus the opendss-model
     validation (power-flow convergence, mismatches, and grid topology —
     radiality, isolation, phase coverage) via run_powerflow_pipeline,
     merging into the same validation_report.txt and also saving a
     standalone powerflow_validation_report.txt — inside the same output
     DSS folder
  5. Renders this circuit's sectioned log (CONVERSION / CONVERSION
     VALIDATION / SOLVER / POWERFLOW VALIDATION / WARNINGS) to
     run_log.txt inside the same output DSS folder

Power-flow-only mode
---------------------
python main.py --powerflow-only -i /path/to/opendss_dir       # one already-converted circuit
python main.py --powerflow-only -i /path/to/root_of_many      # root containing several such folders

Skips conversion (and conversion validation) entirely — no Network.txt/
Equipment.txt/Load.txt or CYME source is needed. -i/--input-root instead
points at a folder that already contains a converted OpenDSS model
(Master.dss + component files) — either directly, or a root directory
whose immediate sub-folders each contain one. Outputs (power-flow workbooks,
powerflow_validation_report.txt, run_log.txt) are written
in place inside each circuit's own folder, same as steps 4-5 above;
-o/--output-root is unused in this mode (only the top-level run log
still goes there). --no-validate/--no-powerflow don't
apply (there's no conversion to validate, and power flow is the whole
point of this mode).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from open_grid_harbor.batch import execute


# ─── defaults ──────────────────────────────────────────────────────────────

DEFAULT_INPUT_ROOT = Path(__file__).parent / "tests" / "data" / "cyme_models" /"ieee_123_node"
DEFAULT_OUTPUT_ROOT = Path(__file__).parent / "output"

# ─── CLI ───────────────────────────────────────────────────────────────────


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert CYME network models to OpenDSS.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-i",
        "--input-root",
        default=DEFAULT_INPUT_ROOT,
        type=Path,
        help="A CYME circuit folder, or a root directory containing such folders.",
    )
    parser.add_argument(
        "-o",
        "--output-root",
        default=DEFAULT_OUTPUT_ROOT,
        type=Path,
        help="Root directory where OpenDSS output folders are written.",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="Skip the post-conversion DSS validation step.",
    )
    parser.add_argument(
        "--no-powerflow",
        action="store_true",
        help="Skip the post-conversion power-flow solve and summary export.",
    )
    parser.add_argument(
        "--powerflow-only",
        action="store_true",
        help=(
            "Skip conversion entirely and just solve an already-converted OpenDSS "
            "model (or every one found directly under --input-root), writing "
            "power-flow outputs in place. --input-root must point "
            "at a folder with Master.dss, or a root of such folders. "
            "--output-root/--no-validate/--no-powerflow are unused in this mode."
        ),
    )
    parser.add_argument(
        "--log-file",
        default=None,
        type=Path,
        help="Path for the conversion log file (default: <output-root>/conversion.log).",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    sys.exit(
        execute(
            args.input_root,
            args.output_root,
            validate=not args.no_validate,
            powerflow=not args.no_powerflow,
            powerflow_only=args.powerflow_only,
            log_file=args.log_file,
        )
    )


if __name__ == "__main__":
    main()
