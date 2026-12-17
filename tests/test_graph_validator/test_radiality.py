"""Tests for check_radiality_dss's per-phase loop detection.

Pure nx.Graph-level tests, same style as test_phase_coverage_issues.py — no
live DSS engine needed.
"""

from __future__ import annotations

import networkx as nx

from open_grid_harbor.validation.graph_validator import check_radiality_dss


def test_diverging_and_reconverging_single_phase_laterals_are_not_a_loop():
    # A 3-phase trunk splits at "common" into a phase-A-only lateral and a
    # phase-B/C-only lateral, both reconverging at "conv" before continuing
    # downstream as 3-phase again. Ignoring phases, this is a structural
    # cycle (two distinct paths between common and conv) — but no single
    # phase's conductor ever closes a loop, so it must NOT be reported.
    graph = nx.Graph()
    graph.add_edge("src", "common", type="line", name="trunk", phases={"A", "B", "C"})
    graph.add_edge("common", "left", type="line", name="lateralA", phases={"A"})
    graph.add_edge("left", "conv", type="line", name="lateralA2", phases={"A"})
    graph.add_edge("common", "right", type="line", name="lateralBC", phases={"B", "C"})
    graph.add_edge("right", "conv", type="line", name="lateralBC2", phases={"B", "C"})
    graph.add_edge("conv", "down", type="line", name="downstream", phases={"A", "B", "C"})

    assert check_radiality_dss(graph) == []


def test_genuine_same_phase_parallel_path_is_still_a_loop():
    # Two distinct phase-A-only paths between "src" and "end" — a real
    # redundant feed for phase A, so this must still be flagged.
    graph = nx.Graph()
    graph.add_edge("src", "mid1", type="line", name="pathA1", phases={"A"})
    graph.add_edge("mid1", "end", type="line", name="pathA2", phases={"A"})
    graph.add_edge("src", "mid2", type="line", name="pathA3", phases={"A"})
    graph.add_edge("mid2", "end", type="line", name="pathA4", phases={"A"})

    cycles = check_radiality_dss(graph)

    assert len(cycles) == 1
    assert set(cycles[0]) == {"src", "mid1", "end", "mid2"}


def test_full_three_phase_loop_is_reported_once_not_three_times():
    # A triangle where every edge carries all three phases is a loop under
    # each of the A/B/C subgraphs individually — it must be deduped down to
    # a single reported loop, not one per phase.
    graph = nx.Graph()
    graph.add_edge("a", "b", type="line", name="L1", phases={"A", "B", "C"})
    graph.add_edge("b", "c", type="line", name="L2", phases={"A", "B", "C"})
    graph.add_edge("c", "a", type="line", name="L3", phases={"A", "B", "C"})

    cycles = check_radiality_dss(graph)

    assert len(cycles) == 1
    assert set(cycles[0]) == {"a", "b", "c"}


def test_radial_tree_has_no_loops():
    graph = nx.Graph()
    graph.add_edge("src", "a", type="line", name="L1", phases={"A", "B", "C"})
    graph.add_edge("a", "b", type="line", name="L2", phases={"A"})
    graph.add_edge("a", "c", type="line", name="L3", phases={"B", "C"})

    assert check_radiality_dss(graph) == []
