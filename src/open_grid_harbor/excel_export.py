"""Assembles a power-flow run's various computed row sets into three xlsx
workbooks — the on-disk deliverable for `powerflow_summary`/CSV output that
one CSV-per-result-set used to be.

Every row set comes from elsewhere (open_grid_harbor.powerflow's
build_powerflow_summary/build_powerflow_summary_rows/
build_topology_issue_rows) — this module's only job is grouping and writing
them, so a single power-flow run's whole output set can be regrouped into
different workbooks/sheet names without touching how any of that data is
computed. See pipeline.run_powerflow_pipeline for the call site.

Workbooks (all three always written, even with zero-row sheets — same
"predictable, always-present download" convention the individual CSVs this
replaced already had for load_mismatch.csv/gen_mismatch.csv):

  power_flow_results.xlsx
    summary     <- build_powerflow_summary_rows (was powerflow_summary.csv)
    voltage     <- PowerFlowSummary.voltage_rows (was voltage_results.csv)
    powerflow   <- PowerFlowSummary.power_rows   (was powerflow_results.csv)
    loads       <- PowerFlowSummary.load_rows    (was load_summary.csv)
    generators  <- PowerFlowSummary.pv_rows      (was gen_summary.csv)

  warnings.xlsx
    load_mismatch          <- PowerFlowSummary.load_mismatch_rows
    gen_mismatch            <- PowerFlowSummary.pv_mismatch_rows
    loops                    <- build_topology_issue_rows()["loop_rows"]
    isolated_buses          <- build_topology_issue_rows()["isolated_rows"]
    phase_coverage_issues  <- build_topology_issue_rows()["phase_rows"]
    zero_kw_loads            <- PowerFlowSummary.zero_kw_load_rows

  asset_inventory.xlsx
    asset_inventory <- PowerFlowSummary.inventory_rows (was asset_inventory.csv)

Sheets are written with openpyxl's write-only mode (``Workbook(write_only=
True)`` + ``Worksheet.append()`` per row) rather than
``pandas.DataFrame.to_excel()`` — to_excel() builds and retains a real Cell
object per cell before serializing, which dominates a whole power-flow run's
wall-clock time on a large circuit (measured: ~75% of it, on an 8500-bus
model, almost all in openpyxl Cell construction). write-only mode streams
each row straight to the zip's XML part and discards it immediately, with
no per-cell object and no difference in the files it produces. Every row
set passed in here is already JSON-safe (see PowerFlowSummary's own
docstring / open_grid_harbor.powerflow._json_safe_rows) — no NaN or numpy
scalars ever reach this module, so unlike to_excel() there's no
NaN-to-blank-cell coercion to reproduce here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook

from open_grid_harbor.powerflow import (
    PowerFlowSummary,
    _ASSET_INVENTORY_COLUMNS,
    _ISOLATED_BUS_COLUMNS,
    _LOAD_COLUMNS,
    _LOOP_COLUMNS,
    _PHASE_COVERAGE_COLUMNS,
    _POWER_COLUMNS,
    _PV_COLUMNS,
    _VOLTAGE_COLUMNS,
)


def _write_sheet(
    workbook: Workbook, sheet_name: str, columns: list[str], rows: list[dict[str, Any]]
) -> None:
    """Append a write-only worksheet named ``sheet_name`` to ``workbook``:
    ``columns`` as its header row (skipped when ``columns`` is itself
    empty — the summary sheet's "no rows at all, so no columns to derive a
    header from either" case, see write_powerflow_excel_workbooks), then one
    data row per entry in ``rows``, values pulled in that same column order
    (``None`` for any column absent from a given row dict — the same blank-
    cell result pandas' to_excel() previously gave a missing/NaN value).
    """
    worksheet = workbook.create_sheet(sheet_name)
    if columns:
        worksheet.append(columns)
    for row in rows:
        worksheet.append([row.get(column) for column in columns])


def write_powerflow_excel_workbooks(
    output_path: Path,
    summary_rows: list[dict[str, Any]],
    pf_summary: PowerFlowSummary,
    topology_rows: dict[str, list[dict[str, Any]]],
) -> None:
    """Write power_flow_results.xlsx, warnings.xlsx, and asset_inventory.xlsx
    into ``output_path`` — see the module docstring for exactly which sheet
    each input row set becomes.
    """
    # summary_rows' columns aren't a fixed constant like every other sheet's
    # (build_powerflow_summary_rows' own schema, not this module's) —
    # derived from its first row, since every row it returns shares the
    # same keys (see that function's own docstring). Empty only when there
    # is no circuit to report on at all, matching to_excel()'s previous
    # behavior of writing a header-less, columnless "summary" sheet in that
    # case.
    summary_columns = list(summary_rows[0].keys()) if summary_rows else []

    workbook = Workbook(write_only=True)
    _write_sheet(workbook, "summary", summary_columns, summary_rows)
    _write_sheet(workbook, "voltage", _VOLTAGE_COLUMNS, pf_summary.voltage_rows)
    _write_sheet(workbook, "powerflow", _POWER_COLUMNS, pf_summary.power_rows)
    _write_sheet(workbook, "loads", _LOAD_COLUMNS, pf_summary.load_rows)
    _write_sheet(workbook, "generators", _PV_COLUMNS, pf_summary.pv_rows)
    workbook.save(output_path / "power_flow_results.xlsx")

    workbook = Workbook(write_only=True)
    _write_sheet(workbook, "load_mismatch", _LOAD_COLUMNS, pf_summary.load_mismatch_rows)
    _write_sheet(workbook, "gen_mismatch", _PV_COLUMNS, pf_summary.pv_mismatch_rows)
    _write_sheet(workbook, "loops", _LOOP_COLUMNS, topology_rows.get("loop_rows", []))
    _write_sheet(
        workbook, "isolated_buses", _ISOLATED_BUS_COLUMNS, topology_rows.get("isolated_rows", [])
    )
    _write_sheet(
        workbook, "phase_coverage_issues", _PHASE_COVERAGE_COLUMNS, topology_rows.get("phase_rows", [])
    )
    _write_sheet(workbook, "zero_kw_loads", _LOAD_COLUMNS, pf_summary.zero_kw_load_rows)
    workbook.save(output_path / "warnings.xlsx")

    workbook = Workbook(write_only=True)
    _write_sheet(workbook, "asset_inventory", _ASSET_INVENTORY_COLUMNS, pf_summary.inventory_rows)
    workbook.save(output_path / "asset_inventory.xlsx")
