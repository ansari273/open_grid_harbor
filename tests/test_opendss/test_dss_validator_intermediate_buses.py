"""Tests for validation rule 2f (spurious intermediate transformer buses)."""

from open_grid_harbor.validation.dss_validator import (
    _check_intermediate_buses,
    _connected_buses,
    _parse_dss_object,
)

_XFMR = _parse_dss_object(
    "new Transformer.REG1 Phases=1 Windings=2 Buses=(150_primary.1, 149.1) XfmrCode=CODE1"
)


def test_generated_bus_connected_to_a_line_is_not_flagged():
    line = _parse_dss_object("new Line.L1 Bus1=150.1.2.3 Bus2=150_PRIMARY.1.2.3 Length=1")
    assert _check_intermediate_buses([_XFMR], _connected_buses([line])) == []


def test_cyme_node_with_a_generated_looking_name_is_not_flagged():
    xfmr = _parse_dss_object("new Transformer.T1 Buses=(Node_5_12.1, node_5_13.1) XfmrCode=CODE1")
    assert _check_intermediate_buses([xfmr], {"node_5_12", "node_5_13"}) == []


def test_generated_bus_that_leads_nowhere_is_still_flagged():
    issues = _check_intermediate_buses([_XFMR], {"149"})
    assert [(issue.rule, issue.asset) for issue in issues] == [("2f", "REG1")]
