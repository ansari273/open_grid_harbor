"""Cross-cutting collector for conversion warnings that are logged inline as
they occur but also need to be recapped together in the run-level summary.

Mappers record cases as they're found; batch.py drains the collector once per
circuit (via pop_ambiguous_capacitor_controls) so entries stay grouped by the
circuit they came from instead of leaking across circuits.
"""

_ambiguous_capacitor_controls: list[tuple[str, str]] = []
_disabled_regulator_phases: list[tuple[str, str]] = []


def record_ambiguous_capacitor_control(capacitor_name: str, reason: str) -> None:
    _ambiguous_capacitor_controls.append((capacitor_name, reason))


def pop_ambiguous_capacitor_controls() -> list[tuple[str, str]]:
    """Return the collected (capacitor_name, reason) cases and clear the collector."""
    collected = list(_ambiguous_capacitor_controls)
    _ambiguous_capacitor_controls.clear()
    return collected


def record_disabled_regulator_phase(regulator_name: str, reason: str) -> None:
    _disabled_regulator_phases.append((regulator_name, reason))


def pop_disabled_regulator_phases() -> list[tuple[str, str]]:
    """Return the collected (regulator_name, reason) cases and clear the collector."""
    collected = list(_disabled_regulator_phases)
    _disabled_regulator_phases.clear()
    return collected
