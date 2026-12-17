"""Grid topology validation using networkx, built directly from a compiled/solved
AltDSS engine rather than the pre-conversion CYME/GDM `system` object.

The CYME/GDM system graph can diverge from the real electrical topology in ways
that have nothing to do with the actual circuit (a branch type not handled, a
bus-name mismatch, etc.) — that showed up as buses flagged "isolated" even
though they have a perfectly good voltage once the converted circuit is
solved. Building the graph from the compiled AltDSS engine instead — the same
object that produced the power-flow solution — means switch states and
connectivity always match what actually got solved.

Validates three properties of a CYME→OpenDSS conversion:
  a) Radiality — the operating topology must be a tree (no loops).
  b) Phase coverage — phases may only narrow (or stay the same) moving
     downstream along lines, resetting at each transformer secondary winding.
  c) Isolation — every bus must be reachable from a source, distinguishing a
     genuine disconnection from one that's only cut off by a currently-open
     (normally-open tie) switch.

All findings are emitted as loguru warnings so they show up in the
conversion log without stopping the conversion.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING, Any

import networkx as nx
from loguru import logger

if TYPE_CHECKING:
    pass


# DSS terminal/node numbers 1/2/3 correspond to phases A/B/C.
_TERM_TO_PHASE_LETTER: dict[int, str] = {1: "A", 2: "B", 3: "C"}


def _bus_name(bus_spec: str) -> str:
    return bus_spec.split(".", 1)[0]


def _phases_from_bus_spec(bus_spec: str) -> set[str]:
    """Parse the phase letters implied by a 'bus.1.2.3'-style bus spec.

    No suffix at all means all phases (matches OpenDSS's own convention).
    A suffix that *is* given but names only terminal numbers outside 1/2/3 —
    an auxiliary/temporary node a model wires in for internal bookkeeping
    (e.g. a jumper node on an autotransformer-style regulator winding, never
    a real phase) — correctly yields an empty set rather than falling back
    to "all phases": that fallback is only for the *no-suffix* case above,
    not for "a suffix was given but none of it was a real phase."
    """
    _, _, suffix = bus_spec.partition(".")
    if not suffix:
        return {"A", "B", "C"}
    return {
        _TERM_TO_PHASE_LETTER[int(tok)]
        for tok in suffix.split(".")
        if tok.isdigit() and int(tok) in _TERM_TO_PHASE_LETTER
    }


def build_grid_graph_from_dss(dss_engine) -> tuple[nx.Graph, nx.Graph, set[str]]:
    """Build undirected connectivity graphs directly from a compiled AltDSS engine.

    Two graphs are returned so callers can tell a genuinely disconnected bus
    apart from one that is only cut off by a currently-open (normally-open
    tie) switch:

    Returns
    -------
    graph_all : nx.Graph
        Every enabled Line/Transformer/series-Capacitor/series-Reactor edge,
        with normally-open switches included as if they were closed — the
        full physical connectivity. Edges carry ``name``, ``type``,
        ``is_open_switch``, ``is_switch``, and ``phases``. Nodes for buses
        with a *shunt* Capacitor/Reactor (the common case — see Bus2 handling
        below), or with a Load/PVSystem/Storage (always single-terminal, so
        always node-attached — no Bus2 case for these), carry a
        ``shunt_devices`` list of ``{"name", "type"}`` dicts (``type`` one of
        "capacitor"/"reactor"/"load"/"pvsystem"/"storage"), even if that bus has no
        Line/Transformer edge of its own.
    graph_operating : nx.Graph
        Same as ``graph_all`` but with edges for currently-open switches
        removed — the actual energized topology the power flow solved.
    source_buses : set[str]
        Bus names of all Vsource (feeder-head) objects.

    Notes
    -----
    A single bus pair is often wired by *multiple* elements — most commonly a
    3-phase device modeled as three separate single-phase Line/Transformer
    objects (e.g. per-phase regulators), each carrying only its own phase.
    Elements sharing a bus pair are merged (phases unioned) rather than
    letting a plain ``nx.Graph.add_edge`` silently overwrite the earlier one,
    which would otherwise drop two of the three phases.
    """

    # (bus1, bus2) -> list of {"name", "type", "phases", "is_open", "is_switch"}
    # for every *enabled* element connecting that pair (both directions collapsed).
    raw_edges: dict[tuple[str, str], list[dict]] = defaultdict(list)
    # bus -> [{"name", "type"}] for shunt (single-bus) Capacitors/Reactors —
    # not branches, so they're node-attached rather than an edge.
    shunt_devices: dict[str, list[dict]] = defaultdict(list)

    def _add_raw_edge(
        b1: str, b2: str, name: str, etype: str, phases: set[str], is_open: bool, is_switch: bool = False
    ) -> None:
        if b1 == b2:
            # Both terminals resolve to the same bus — never a real branch to
            # another location. The one case this actually arises from: a
            # transformer wound autotransformer-style, where a winding's
            # "far" terminal is a temporary/auxiliary node (e.g. ".4") on the
            # *same* bus rather than a second bus, so _bus_name collapses
            # both ends to one name. Silently dropping it (rather than adding
            # a self-loop) is what keeps that temporary node out of the
            # exported graph entirely, and avoids a degenerate single-node
            # "edge" that downstream consumers expecting
            # two distinct endpoints can't handle.
            return
        key = (b1, b2) if b1 <= b2 else (b2, b1)
        raw_edges[key].append(
            {"name": name, "type": etype, "phases": phases, "is_open": is_open, "is_switch": is_switch}
        )

    line = dss_engine.Line
    line_names = list(line.Name)
    if line_names:
        bus1_specs = list(line.Bus1)
        bus1 = [_bus_name(b) for b in bus1_specs]
        bus2 = [_bus_name(b) for b in line.Bus2]
        phases = [_phases_from_bus_spec(b) for b in bus1_specs]
        enabled = list(line.Enabled)

        # Tracked separately from open_switch_names: a switch that's
        # currently *closed* still needs to be identified as a switch,
        # not a plain line.
        switch_names: set[str] = set()
        open_switch_names: set[str] = set()
        for switch in line.batch(Switch=True):
            switch_names.add(switch.Name)
            num_phases = switch.NumPhases()
            if any(
                switch.IsOpen(1, node + 1) or switch.IsOpen(2, node + 1)
                for node in range(num_phases)
            ):
                open_switch_names.add(switch.Name)

        for name, b1, b2, ph, is_enabled in zip(line_names, bus1, bus2, phases, enabled):
            if not is_enabled:
                continue
            _add_raw_edge(b1, b2, name, "line", ph, name in open_switch_names, name in switch_names)

    transformer = dss_engine.Transformer
    xfmr_names = list(transformer.Name)
    if xfmr_names:
        xfmr_buses = list(transformer.Buses)
        xfmr_enabled = list(transformer.Enabled)
        for name, buses, is_enabled in zip(xfmr_names, xfmr_buses, xfmr_enabled):
            if not is_enabled or len(buses) < 2:
                continue
            # Star the primary (winding 0) to every other winding so 3+ winding
            # transformers (e.g. center-tapped secondaries) stay fully connected,
            # not just the first two windings.
            #
            # Each star edge carries *that winding's own* phase set, not the union
            # across all windings: check_phase_coverage_dss treats a transformer
            # edge as a reset point, where the winding's own composition becomes
            # the new downstream baseline (a transformer commonly relabels/creates
            # phases on its secondary, e.g. a single-phase secondary tapped off a
            # two-phase primary). Inflating it with the primary's phases would let
            # a downstream line silently carry a phase the secondary never had.
            # Multiple elements sharing the same bus pair (e.g. three single-phase
            # transformers forming one 3-phase bank) are still unioned together
            # below, by name, when raw_edges are merged into the graph.
            primary_bus = _bus_name(buses[0])
            added_any_edge = False
            for winding_bus_spec in buses[1:]:
                secondary_bus = _bus_name(winding_bus_spec)
                winding_phases = _phases_from_bus_spec(winding_bus_spec)
                if secondary_bus != primary_bus:
                    _add_raw_edge(
                        primary_bus, secondary_bus, name, "transformer", winding_phases, False
                    )
                    added_any_edge = True
            if not added_any_edge:
                # Every winding's own "far" terminal resolves to the same bus
                # as the primary (see _add_raw_edge's own b1 == b2 doc
                # comment — a genuine autotransformer-style regulator, common
                # for a single-phase line regulator, with no real second
                # location at all). Falls back to the same shunt-device
                # marker treatment as a shunt Capacitor/Reactor above, rather
                # than vanishing from the exported graph entirely — this is
                # the only asset type that used to have no such fallback, so
                # a regulator modeled this way (as opposed to via a "_cable"
                # intermediate bus, which does produce a real 2-endpoint
                # edge) never got a marker at all.
                shunt_devices[primary_bus].append({"name": name, "type": "transformer"})

    # Capacitors and Reactors default to a shunt (Yg) connection — Bus2
    # defaults to Bus1 unless explicitly given a different bus — so most of
    # these are node-attached markers, not branches. The rarer case where
    # Bus2 is a genuinely different bus (a series capacitor/reactor) is
    # still added as a real edge via _add_raw_edge, same as Line/Transformer.
    for dss_class, etype in ((dss_engine.Capacitor, "capacitor"), (dss_engine.Reactor, "reactor")):
        names = list(dss_class.Name)
        if not names:
            continue
        bus1_specs = list(dss_class.Bus1)
        bus2_specs = list(dss_class.Bus2)
        enabled = list(dss_class.Enabled)
        for name, b1_spec, b2_spec, is_enabled in zip(names, bus1_specs, bus2_specs, enabled):
            if not is_enabled:
                continue
            b1 = _bus_name(b1_spec)
            b2 = _bus_name(b2_spec) if b2_spec else b1
            if b2 != b1:
                _add_raw_edge(b1, b2, name, etype, _phases_from_bus_spec(b1_spec), False)
            else:
                shunt_devices[b1].append({"name": name, "type": etype})

    # Load/PVSystem/Storage are always single-terminal (Bus1 only, no Bus2 —
    # unlike Capacitor/Reactor, OpenDSS gives these no series-connection
    # option), so every enabled one is node-attached, same shunt_devices
    # treatment as a shunt Capacitor/Reactor above.
    for dss_class, etype in (
        (dss_engine.Load, "load"),
        (dss_engine.PVSystem, "pvsystem"),
        (dss_engine.Storage, "storage"),
    ):
        names = list(dss_class.Name)
        if not names:
            continue
        bus1_specs = list(dss_class.Bus1)
        enabled = list(dss_class.Enabled)
        for name, b1_spec, is_enabled in zip(names, bus1_specs, enabled):
            if not is_enabled:
                continue
            shunt_devices[_bus_name(b1_spec)].append({"name": name, "type": etype})

    graph_all = nx.Graph()
    graph_operating = nx.Graph()

    for (b1, b2), elements in raw_edges.items():
        names = [e["name"] for e in elements]
        types = {e["type"] for e in elements}
        etype = types.pop() if len(types) == 1 else "mixed"
        combined_name = names[0] if len(names) == 1 else ", ".join(names)

        all_phases: set[str] = set()
        for e in elements:
            all_phases |= e["phases"]
        # The merged pair only reads as "open" in graph_all if *every* element
        # between it is open — a single closed parallel element keeps it live.
        # is_switch, though, is an "any" — if even one parallel element is a
        # switch device, the merged edge should render as a switch.
        all_open = all(e["is_open"] for e in elements)
        any_switch = any(e["is_switch"] for e in elements)
        graph_all.add_edge(
            b1, b2, name=combined_name, type=etype, is_open_switch=all_open,
            is_switch=any_switch, phases=all_phases,
        )

        closed_elements = [e for e in elements if not e["is_open"]]
        if closed_elements:
            operating_phases: set[str] = set()
            for e in closed_elements:
                operating_phases |= e["phases"]
            operating_names = [e["name"] for e in closed_elements]
            operating_types = {e["type"] for e in closed_elements}
            operating_type = operating_types.pop() if len(operating_types) == 1 else "mixed"
            operating_name = (
                operating_names[0] if len(operating_names) == 1 else ", ".join(operating_names)
            )
            operating_switch = any(e["is_switch"] for e in closed_elements)
            graph_operating.add_edge(
                b1, b2, name=operating_name, type=operating_type,
                is_open_switch=False, is_switch=operating_switch, phases=operating_phases,
            )

    for bus, devices in shunt_devices.items():
        for g in (graph_all, graph_operating):
            if bus not in g:
                g.add_node(bus)
            g.nodes[bus].setdefault("shunt_devices", []).extend(devices)

    source_buses = {_bus_name(b) for b in dss_engine.Vsource.Bus1}

    return graph_all, graph_operating, source_buses


def check_isolated_dss(
    graph_all: nx.Graph,
    graph_operating: nx.Graph,
    source_buses: set[str],
    all_bus_names: set[str] | None = None,
) -> dict:
    """Find buses unreachable from a source in the solved AltDSS topology.

    Cross-references two graphs built by ``build_grid_graph_from_dss``:
    a bus unreachable in ``graph_operating`` but reachable in ``graph_all``
    is only cut off by a currently-open (normally-open tie) switch — that is
    expected/benign, not a conversion defect. A bus unreachable in *both*
    graphs is genuinely disconnected from any source.

    Returns
    -------
    dict with keys:
        "isolated"          : buses disconnected regardless of switch state
        "isolated_tie_fed"  : buses only cut off by an open switch
    """
    all_nodes = set(all_bus_names) if all_bus_names is not None else set(graph_all.nodes)
    all_nodes |= set(graph_all.nodes) | set(graph_operating.nodes)

    if not all_nodes:
        return {"isolated": [], "isolated_tie_fed": []}

    valid_sources = [s for s in source_buses if s in graph_all]
    if not valid_sources:
        logger.warning(
            f"[TOPO-DSS] No source bus(es) {sorted(source_buses)} found in the DSS graph — "
            "skipping isolation check"
        )
        return {"isolated": [], "isolated_tie_fed": []}

    reachable_operating: set[str] = set()
    reachable_all: set[str] = set()
    for src in valid_sources:
        if graph_operating.has_node(src):
            reachable_operating |= nx.node_connected_component(graph_operating, src)
        reachable_all |= nx.node_connected_component(graph_all, src)

    unreachable = all_nodes - reachable_operating
    isolated_tie_fed = sorted(b for b in unreachable if b in reachable_all)
    isolated = sorted(b for b in unreachable if b not in reachable_all)

    if isolated:
        logger.warning(
            f"[TOPO-DSS] {len(isolated)} bus(es) are disconnected from the source in the "
            "solved AltDSS model — first 10: " + ", ".join(isolated[:10])
        )
    if isolated_tie_fed:
        logger.info(
            f"[TOPO-DSS] {len(isolated_tie_fed)} bus(es) are only reachable through a "
            "currently-open (normally-open tie) switch — first 10: "
            + ", ".join(isolated_tie_fed[:10])
        )
    if not isolated and not isolated_tie_fed:
        logger.info("[TOPO-DSS] Isolation OK — all buses reachable from a source")

    return {"isolated": isolated, "isolated_tie_fed": isolated_tie_fed}


def check_radiality_dss(graph: nx.Graph) -> list[list[str]]:
    """Detect loops in the operating topology built from a solved AltDSS engine.

    Runs against ``graph_operating`` (currently-open switches already excluded),
    so a detected cycle is a genuine loop in how the circuit is actually energized
    right now — not an artifact of a normally-open tie switch that's meant to
    provide an alternate path.

    Detection is per-phase, not on the plain (phase-agnostic) topology: two
    buses connected by two structurally distinct paths are only a real
    electrical loop if the *same* phase closes the cycle. A common pattern
    that is NOT a loop — a 3-phase trunk that splits (phase A one way,
    phases B/C the other way) and reconverges downstream — looks like a
    cycle if phases are ignored, but no single phase's conductor ever forms
    a closed path, so nothing actually loops back on itself. Building one
    subgraph per phase (only the edges that carry that phase) and running
    cycle detection on each avoids that false positive, while still
    catching a genuine same-phase parallel path (e.g. two redundant phase-A
    feeds between the same two points).

    Returns a list of cycles; each cycle is a list of bus names — the same
    cycle found under more than one phase (e.g. a full 3-phase loop, caught
    in each of the A/B/C subgraphs) is reported once. Logs a warning for
    each loop found, including which phase(s) actually close it.
    """
    # cycle edge-set (frozenset of sorted bus-pair tuples) -> {"cycle": [...],
    # "phases": {...}} — keyed by edges rather than just the node set so two
    # genuinely different cycles that happen to touch the same buses aren't
    # collapsed into one.
    cycles_by_edges: dict[frozenset, dict[str, Any]] = {}

    for phase in ("A", "B", "C"):
        phase_edges = [
            (u, v) for u, v, data in graph.edges(data=True) if phase in data.get("phases", set())
        ]
        if not phase_edges:
            continue
        phase_graph = nx.Graph()
        phase_graph.add_edges_from(phase_edges)
        try:
            phase_cycles = nx.cycle_basis(phase_graph)
        except Exception as exc:
            logger.warning(f"[TOPO-DSS] Radiality check failed for phase {phase}: {exc}")
            continue
        for cycle in phase_cycles:
            edge_key = frozenset(
                tuple(sorted((cycle[i], cycle[(i + 1) % len(cycle)])))
                for i in range(len(cycle))
            )
            entry = cycles_by_edges.get(edge_key)
            if entry is None:
                cycles_by_edges[edge_key] = {"cycle": cycle, "phases": {phase}}
            else:
                entry["phases"].add(phase)

    cycles = [entry["cycle"] for entry in cycles_by_edges.values()]

    if cycles:
        logger.warning(
            f"[TOPO-DSS] Non-radial system: {len(cycles)} loop(s) detected in the operating topology"
        )
        for i, entry in enumerate(cycles_by_edges.values(), 1):
            cycle = entry["cycle"]
            phases = sorted(entry["phases"])
            preview = " ->".join(cycle[:6])
            suffix = " ->…" if len(cycle) > 6 else ""
            logger.warning(
                f"  Loop {i}: {preview}{suffix} ({len(cycle)} buses, phase(s) {phases})"
            )
    else:
        logger.info("[TOPO-DSS] Radiality OK — no loops detected")

    return cycles


def _load_phase_requirements_from_dss(dss_engine) -> list[dict[str, Any]]:
    """[{"name": load_name, "bus": bus_name, "phases": {...}}, …] for every
    load in a solved AltDSS engine — one entry per *load*, not aggregated by
    bus, so a phase-coverage issue can be attributed to the specific asset
    that has it (see check_phase_coverage_dss) even when several loads share
    one bus.
    """
    load = dss_engine.Load
    load_names = list(load.Name)
    if not load_names:
        return []

    return [
        {"name": name, "bus": _bus_name(bus_spec), "phases": _phases_from_bus_spec(bus_spec)}
        for name, bus_spec in zip(load_names, load.Bus1)
    ]


def _bfs_distances(graph: nx.Graph, source_buses: list[str]) -> dict[str, int]:
    """Hop count from the nearest source bus, multi-source BFS (every source
    starts at distance 0 simultaneously). Used purely to orient each edge
    "upstream"/"downstream" for _compute_bus_phases/check_phase_coverage_dss
    — the smaller-distance endpoint is upstream. A bus unreachable from any
    source has no entry (mirrors check_isolated_dss, which reports those
    separately).
    """
    dist: dict[str, int] = {}
    queue: deque[str] = deque()
    for s in source_buses:
        if s in graph and s not in dist:
            dist[s] = 0
            queue.append(s)
    while queue:
        u = queue.popleft()
        for v in graph.neighbors(u):
            if v not in dist:
                dist[v] = dist[u] + 1
                queue.append(v)
    return dist


def _compute_bus_phases(
    graph: nx.Graph, source_buses: list[str], dist: dict[str, int]
) -> dict[str, set[str]]:
    """The set of phases actually energized/available at each bus — the
    union of every phase that reaches it via *any* upstream supply path,
    not just one of them.

    A bus is commonly fed by more than one upstream path carrying disjoint
    phases (e.g. a 3-phase trunk splits into a phase-A lateral and a
    phase-B/C lateral that reconverge downstream at a shared bus) — that is
    a perfectly normal, non-looping configuration (see check_radiality_dss's
    per-phase loop detection), and the converging bus genuinely has all
    three phases available even though no *single* upstream edge carries
    all three, and even though the phase-A path and the phase-B/C path can
    easily have different hop counts back to the source (a single combined
    "closest edge wins" BFS gets this wrong — it can mis-orient which side
    of an edge is upstream for one phase based on a *different* phase's
    shorter path). Computing reachability independently per phase avoids
    that: each phase can only ever propagate along edges that actually
    carry it, so a longer same-phase path is never overridden by a shorter
    different-phase one.

      * Crossing a *line* (incl. switch/fuse/recloser): phase p only
        propagates across if the edge itself carries p AND the upstream
        side already has p — a line can't manufacture a phase it wasn't
        given.
      * Crossing a *transformer* winding (or any other non-line boundary —
        a series capacitor/reactor, or a bus pair with more than one
        element type): resets. Phase p propagates from the primary side to
        the secondary side (never the reverse — a transformer's secondary
        composition must not leak back onto its primary) as soon as the
        edge's own (secondary-side) composition includes p and the primary
        side is reachable from source *at all* (by any phase, via ``dist``)
        — a transformer legitimately creates/relabels phases on its
        secondary (e.g. a single-phase secondary tapped off a two-phase
        primary), so it isn't gated on the primary already carrying that
        same phase label. ``dist`` (see _bfs_distances) — the smaller side
        of the pair — picks out which endpoint is the primary: unlike a
        line's own phase-specific supply direction (which a single combined
        hop count can mis-orient, see above), a transformer's
        primary/secondary relationship is fixed by the model itself and
        doesn't vary per phase, so plain hop-count is a safe, unambiguous
        way to recover the orientation that raw graph construction (a
        lexically-sorted bus pair) doesn't preserve.

    Source buses provide every phase unconstrained. A bus unreachable from
    any source (by any phase) has no entry.
    """
    valid_sources = [s for s in source_buses if s in graph]

    bus_phases: dict[str, set[str]] = defaultdict(set)
    for phase in ("A", "B", "C"):
        seen: set[str] = set(valid_sources)
        # Seed every reset-boundary edge whose primary (nearer-to-source)
        # side is reachable at all and whose own composition includes this
        # phase — independent of BFS order, since a transformer's ability
        # to create a phase doesn't depend on visiting its primary via that
        # same phase first (it may never be visited via that phase at all,
        # e.g. a 2-phase primary creating a single-phase secondary on the
        # third letter).
        for a, b, edge_data in graph.edges(data=True):
            if edge_data.get("type") == "line" or phase not in edge_data.get("phases", set()):
                continue
            da, db = dist.get(a), dist.get(b)
            if da is None or db is None:
                continue  # unreachable — already reported by the isolation check
            secondary = b if da <= db else a
            seen.add(secondary)

        queue: deque[str] = deque(seen)
        while queue:
            u = queue.popleft()
            for v in graph.neighbors(u):
                if v in seen:
                    continue
                edge_data = graph.get_edge_data(u, v) or {}
                if edge_data.get("type") != "line" or phase not in edge_data.get("phases", set()):
                    continue
                seen.add(v)
                queue.append(v)

        for bus in seen:
            bus_phases[bus].add(phase)

    return dict(bus_phases)


def check_phase_coverage_dss(
    graph: nx.Graph, loads: list[dict[str, Any]], source_buses: set[str]
) -> list[dict[str, Any]]:
    """Verify phases only narrow (or stay the same) moving downstream along lines,
    resetting at each transformer secondary winding, and that every load's required
    phases are present on the branch(es) that actually feed it.

    Every check here is against a bus's *own* energized phase set (see
    _compute_bus_phases — the union of everything that actually reaches it,
    from however many directions), never a single upstream asset's phases in
    isolation. A bus fed from more than one direction with disjoint phases
    (e.g. phase A arrives via one lateral, phases B/C via another, both
    converging on the same bus) is not an inconsistency merely because no
    one asset feeding it carries all three — only a phase a downstream
    asset needs that the bus genuinely doesn't have, from any direction, is.

      * Crossing a *line* (incl. switch/fuse/recloser): every phase the line
        carries must be energized on at least one of its two buses (via some
        path other than the line itself feeding the other) — a line can't
        carry a phase that never reaches either of its ends from any
        direction. ``_bfs_distances`` is used only to label which side reads
        as "upstream" in the message/row, never to decide whether a phase
        counts as available — see _compute_bus_phases for why a single
        combined hop-count ordering can't be trusted for that.
      * Crossing a *transformer* winding: no such constraint — a transformer
        legitimately creates/relabels phases on its secondary.

    ``loads`` is the per-load list from _load_phase_requirements_from_dss.

    Returns a list of structured issues (each already logged as a warning):
    {"issue_type": "line_extra_phase" | "load_missing_phase", "asset": name,
    "asset_type": "Line" | "Load", "bus": ..., "phases_problem": [...],
    "phases_reference": [...], "message": "<the human-readable warning text>"}
    — one row per asset affected, suitable for a sheet of exactly the assets
    a phase-coverage warning was raised against (see
    powerflow.build_topology_issue_rows / excel_export.write_powerflow_excel_workbooks).
    """
    issues: list[dict[str, Any]] = []

    if not loads:
        logger.info("[PHASE-DSS] No loads found — phase coverage check skipped")
        return issues

    valid_sources = [s for s in source_buses if s in graph]
    if not valid_sources:
        logger.warning(
            f"[PHASE-DSS] No source bus(es) {sorted(source_buses)} found in the DSS graph — "
            "skipping phase coverage check"
        )
        return issues

    dist = _bfs_distances(graph, valid_sources)
    bus_phases = _compute_bus_phases(graph, valid_sources, dist)

    for u, v, edge_data in graph.edges(data=True):
        if edge_data.get("type") != "line":
            continue
        du, dv = dist.get(u), dist.get(v)
        if du is None or dv is None:
            continue  # unreachable — already reported by the isolation check
        upstream, downstream = (u, v) if du <= dv else (v, u)
        edge_phases = edge_data.get("phases", set())
        available = bus_phases.get(upstream, set()) | bus_phases.get(downstream, set())
        extra = edge_phases - available
        if extra:
            comp_name = edge_data.get("name", f"{upstream}->{downstream}")
            msg = (
                f"[PHASE-DSS] Line '{comp_name}' ({upstream} ->{downstream}) carries phase(s) "
                f"{sorted(extra)} not energized on either of its buses ({sorted(available)})"
            )
            logger.warning(msg)
            issues.append({
                "issue_type": "line_extra_phase",
                "asset": comp_name,
                "asset_type": "Line",
                "bus": downstream,
                "phases_problem": sorted(extra),
                "phases_reference": sorted(available),
                "message": msg,
            })

    for load in loads:
        load_bus = load["bus"]
        required = load["phases"]
        if not required or load_bus in valid_sources:
            continue
        supply = bus_phases.get(load_bus)
        if supply is None:
            continue  # unreachable — already reported by the isolation check
        missing = required - supply
        if missing:
            msg = (
                f"[PHASE-DSS] Load '{load['name']}' at '{load_bus}' needs phase(s) "
                f"{sorted(missing)} but its bus only has {sorted(supply)} energized"
            )
            logger.warning(msg)
            issues.append({
                "issue_type": "load_missing_phase",
                "asset": load["name"],
                "asset_type": "Load",
                "bus": load_bus,
                "phases_problem": sorted(missing),
                "phases_reference": sorted(supply),
                "message": msg,
            })

    if not issues:
        logger.info("[PHASE-DSS] Phase coverage OK — all loads reachable with correct phases")

    return issues


def validate_topology_dss(dss_engine) -> dict:
    """Entry point: run all grid topology checks (radiality, isolation, phase
    coverage) directly on a compiled/solved AltDSS engine.

    This is the sole topology-validation entry point — it reflects the exact
    circuit (including switch states) that produced the power-flow solution,
    rather than the pre-conversion CYME/GDM `system` object, which can diverge
    from the real electrical topology.

    Returns
    -------
    dict with keys "loops", "isolated", "isolated_tie_fed", "phase_issues".
    """
    logger.info("=" * 60)
    logger.info("Grid topology validation (AltDSS)")
    logger.info("=" * 60)

    graph_all, graph_operating, source_buses = build_grid_graph_from_dss(dss_engine)
    all_bus_names = {_bus_name(b) for b in dss_engine.Bus.Name()}

    logger.info(
        f"Graph: {len(all_bus_names)} buses, {graph_operating.number_of_edges()} operating "
        f"branch(es), {len(source_buses)} source(s)"
    )

    loops = check_radiality_dss(graph_operating)
    isolation_result = check_isolated_dss(graph_all, graph_operating, source_buses, all_bus_names)

    load_phases = _load_phase_requirements_from_dss(dss_engine)
    phase_issues = check_phase_coverage_dss(graph_operating, load_phases, source_buses)

    total = (
        len(loops) + len(isolation_result["isolated"]) + len(isolation_result["isolated_tie_fed"])
        + len(phase_issues)
    )
    logger.info(f"Validation complete — {total} warning(s) total")
    logger.info("=" * 60)

    return {
        "loops": loops,
        "isolated": isolation_result["isolated"],
        "isolated_tie_fed": isolation_result["isolated_tie_fed"],
        "phase_issues": phase_issues,
    }
