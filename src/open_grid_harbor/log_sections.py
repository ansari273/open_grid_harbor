"""Sectioned log capture.

Groups loguru output by named phase (CONVERSION, CONVERSION VALIDATION,
SOLVER, POWERFLOW VALIDATION, ...) instead of one flat interleaved
stream, so the rendered log text reads as clearly delimited blocks a reader
can jump to directly rather than grepping a flat stream for ad hoc [TAG]
prefixes.

Used by batch.py to write each circuit's run_log.txt.
"""

from __future__ import annotations

from typing import Optional

from loguru import logger

_FORMAT = "{time:HH:mm:ss} | {level: <8} | {message}"


class SectionedLog:
    """Captures loguru messages into named sections, plus a cross-cutting
    WARNINGS bucket collecting every WARNING+ message regardless of which
    section it was logged in (the same behavior batch.py's per-circuit
    warning-tail capture already had for validation_report.txt, generalized
    across the whole run).

    One instance covers one run (one circuit for the CLI) — call close() when done to stop the warnings capture.

    Usage
    -----
        log = SectionedLog()
        try:
            with log.section("CONVERSION"):
                convert_one(...)
            with log.section("SOLVER"):
                run_powerflow_pipeline(...)
        finally:
            log.close()
        text = log.render(["CONVERSION", "SOLVER"])
    """

    def __init__(self) -> None:
        self._sections: dict[str, list[str]] = {}
        self._warnings: list[str] = []
        self._warning_sink_id: Optional[int] = logger.add(
            self._capture_warning,
            level="WARNING",
            filter=lambda record: record["level"].name in ("WARNING", "ERROR", "CRITICAL"),
        )

    def _capture_warning(self, message) -> None:
        self._warnings.append(message.record["message"])

    @property
    def warnings(self) -> list[str]:
        """Every WARNING+ message captured so far in this run, across all
        sections, in the order they occurred. A live snapshot — call again
        after more sections run to see newly captured warnings.
        """
        return list(self._warnings)

    class _Section:
        def __init__(self, parent: "SectionedLog", name: str) -> None:
            self._parent = parent
            self._name = name
            self._sink_id: Optional[int] = None

        def __enter__(self) -> "SectionedLog._Section":
            lines = self._parent._sections.setdefault(self._name, [])
            self._sink_id = logger.add(lines.append, level="INFO", format=_FORMAT)
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            if self._sink_id is not None:
                logger.remove(self._sink_id)
                self._sink_id = None

    def section(self, name: str) -> "SectionedLog._Section":
        """Context manager: every loguru message logged inside the `with`
        block (INFO and above) is captured into the named section, in
        addition to whatever other sinks are already attached (stdout,
        rotating file, etc. are untouched).
        """
        return SectionedLog._Section(self, name)

    def close(self) -> None:
        """Stop capturing warnings. Call once after every section for this
        run has been entered and exited.
        """
        if self._warning_sink_id is not None:
            logger.remove(self._warning_sink_id)
            self._warning_sink_id = None

    def render(self, order: list[str]) -> str:
        """Render '===== SECTION ====='-delimited text: sections in `order`
        that actually captured something, then a trailing WARNINGS section
        aggregating every WARNING+ message across all sections, in the order
        they occurred.
        """
        lines: list[str] = []
        w = lines.append
        for name in order:
            section_lines = self._sections.get(name)
            if not section_lines:
                continue
            w(f"===== {name} =====")
            lines.extend(section_lines)
            w("")

        if self._warnings:
            w("===== WARNINGS =====")
            lines.extend(self._warnings)
            w("")

        return "\n".join(lines)

    def as_dict(self, order: list[str]) -> dict[str, list[str]]:
        """Structured form (section name -> lines) for API response fields
        that want per-section data rather than one flattened text blob.
        """
        result = {name: self._sections[name] for name in order if name in self._sections}
        if self._warnings:
            result["WARNINGS"] = list(self._warnings)
        return result
