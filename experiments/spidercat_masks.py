"""Check the named boundary and cycle masks using a sibling SpiderCat checkout.

Run with PYTHONPATH=.:../spidercat. Both extractors use the original global graph
node IDs here. Only this cross-check has a dependency on the SpiderCat repository.
"""

import csv
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import networkx as nx
from spidercat.fault_analysis import build_graph_dem

import spidercss.cat_at_origin as routing
from experiments.modular_faults import PortModel, set_bits
from experiments.trace_port_pairs import cnot_pairs, labeled_circuit
from spidercss.circuit_extraction import CatStateExtractor
from spidercss.utils import find_pivots_in_matrix


def graph_check(compile_route, kwargs, matrix, basis, checks, logicals, groups):
    trace = {}
    materialize = routing.materialize_matching
    extract = CatStateExtractor.extract

    def capture_matching(graph, forest, dag, matching, row_map, col_map, *rest):
        trace.update(
            graph=graph,
            forest=forest,
            matches={edge: (row_map[edge[0], r], col_map[edge[1], c]) for edge, (r, c) in matching},
        )
        return materialize(graph, forest, dag, matching, row_map, col_map, *rest)

    def capture_flags(extractor, graph, forest, roots, *args, **kw):
        circuit = extract(extractor, graph, forest, roots, *args, **kw)
        raw_flags = measured(circuit)
        trace.update(
            roots=roots,
            raw_cnots=list(cnot_pairs(circuit)),
            flag_edges={raw_flags[i]: tuple(sorted((a, b))) for a, b, i in extractor.flag_measurements},
        )
        return circuit

    def measured(circuit):
        return [t.value for op in circuit if op.name in ("M", "MX") for t in op.targets_copy()]

    with (
        patch.object(routing, "materialize_matching", capture_matching),
        patch.object(CatStateExtractor, "extract", capture_flags),
    ):
        circuit, order, owners = labeled_circuit(compile_route, **kwargs)
    rename = {}
    for raw, actual in zip(trace["raw_cnots"], cnot_pairs(circuit), strict=True):
        rename.update(zip(raw, actual))
    flag_ids = {q: i for i, q in enumerate(measured(circuit))}
    flag_edges = {flag_ids[rename[q]]: e for q, e in trace["flag_edges"].items()}
    pivots, _ = find_pivots_in_matrix(matrix)
    columns = [q for q in range(matrix.shape[1]) if q not in pivots.values()]
    model = PortModel(circuit, owners, matrix, basis, checks, logicals, order, groups)
    summaries = []
    templates = []

    def serialize_spider(owner, root):
        # Internal graph edges never join distinct spiders before materialization.
        nodes = nx.node_connected_component(trace["graph"], root)
        dem = build_graph_dem(trace["graph"].subgraph(nodes), trace["forest"].subgraph(nodes), root=root)
        port_bits = {}
        for i, edge in enumerate(order):
            a, b = trace["matches"][edge]
            if pivots[edge[0]] == owner:
                port_bits[i] = dem.mark_nodes.index(a)
            if columns[edge[1]] == owner:
                port_bits[i + len(order)] = dem.mark_nodes.index(b)
        remaining = set(range(dem.num_qubits)) - set(port_bits.values())
        if len(remaining) != 1:
            raise ValueError("Expected one external data mark per spider")
        (exit_id,) = remaining
        all_marks = (1 << dem.num_qubits) - 1

        def canonical(obs, det):
            # The all-leg cat stabilizer is invisible after gluing the prepared CSS state.
            return (det, min(obs, obs ^ all_marks))

        # Invert the measured flag basis so graph edges can actually drive a score.
        pivots_by_bit = {}
        local_flag_ids = [fid for fid, e in flag_edges.items() if e[0] in nodes]
        for fid in local_flag_ids:
            d = dem.det_masks[dem.edge_to_idx[flag_edges[fid]]]
            flags = 1 << fid
            while d and d.bit_length() in pivots_by_bit:
                other, combination = pivots_by_bit[d.bit_length()]
                d ^= other
                flags ^= combination
            if not d:
                raise ValueError("Measured flags do not form an independent cycle basis")
            pivots_by_bit[d.bit_length()] = d, flags
        if len(pivots_by_bit) != dem.num_detectors:
            raise ValueError("Unmapped graph cycle")

        def flag_coordinates(cycles):
            flags = 0
            while cycles:
                vector, combination = pivots_by_bit[cycles.bit_length()]
                cycles ^= vector
                flags ^= combination
            return flags

        def flag_frame(flags):
            obs = det = 0
            for fid in set_bits(flags):
                e = dem.edge_to_idx[flag_edges[fid]]
                obs ^= dem.unfolded_obs_masks[e]
                det ^= dem.det_masks[e]
            return obs, det

        def graph_key(v):
            flags = (v & model.output_mask) >> model.read_bits
            obs, det = flag_frame(flags)
            if v & model.exit_bit:
                obs ^= 1 << exit_id
            for bit in set_bits(v >> model.offset):
                obs ^= 1 << port_bits[bit]
            return canonical(obs, det)

        edge_lookup = {
            canonical(o, d): i for i, (o, d) in enumerate(zip(dem.unfolded_obs_masks, dem.det_masks))
        }

        # A graph edge is a response label, not a new independent physical fault.
        # Preserve the complementary Pauli's data component when writing a graph representative.
        def physical_label(v):
            key = graph_key(v)
            edge_id = None if key == (0, 0) else edge_lookup[key]
            return edge_id, bool(v & model.conjugate_bit)

        responses = []
        for obs, cycles in zip(dem.unfolded_obs_masks, dem.det_masks):
            flags = flag_coordinates(cycles)
            local_flags = sum(1 << j for j, f in enumerate(local_flag_ids) if flags & (1 << f))
            responses.append((obs ^ flag_frame(flags)[0], local_flags))
        internal_channels = []
        port_channels = {}
        incoming_channels = {
            mark: physical_label(model.raw_incoming[port]) for port, mark in port_bits.items()
        }

        edge_signatures = set(zip(dem.unfolded_obs_masks, dem.det_masks))
        single = {canonical(o, d) for o, d in edge_signatures}
        double = {canonical(o ^ p, d ^ e) for o, d in edge_signatures for p, e in edge_signatures}
        stats = Counter()
        for part_id, (part, who) in enumerate(zip(model.parts, model.part_owners, strict=True)):
            if who != owner:
                continue
            labels = [physical_label(v) for v in part]
            if part_id < len(model.internal):
                internal_channels.append(labels)
            else:
                port_channels[port_bits[part_id - len(model.internal)]] = labels
            # All four Pauli generators on an internal CNOT remain a single fault location.
            # For an inter-spider CNOT this comparison is local to its endpoint.
            outcomes = [0]
            for v in part:
                outcomes += [x ^ v for x in outcomes]
            for v in outcomes[1:]:
                key = graph_key(v)
                bucket = (
                    "silent"
                    if key == (0, 0)
                    else "one_edge"
                    if key in single
                    else "two_edges"
                    if key in double
                    else "more_than_two"
                )
                stats[bucket] += 1
        templates.append(
            {
                "owner": owner,
                "data_mark": exit_id,
                "spreading_pauli": "X" if (owner in pivots.values()) == (basis == "Z") else "Z",
                "edge_responses": responses,
                "boundary_masks": list(dem.unfolded_obs_masks),
                "cycle_masks": list(dem.det_masks),
                "measured_flag_edges": [dem.edge_to_idx[flag_edges[i]] for i in local_flag_ids],
                "internal_channels": internal_channels,
                "port_cnot_halves": port_channels,
                "incoming_at_port": incoming_channels,
                "binding": {
                    "measured_flag_ids": local_flag_ids,
                    "incident_edges": {
                        mark: order[port % len(order)] for port, mark in port_bits.items()
                    },
                },
            }
        )
        summaries.append(
            dict(
                owner=owner,
                marks=dem.num_qubits,
                cycles=dem.num_detectors,
                **{k: stats[k] for k in ("silent", "one_edge", "two_edges", "more_than_two")},
            )
        )

    for owner, root in trace["roots"].items():
        serialize_spider(owner, root)
    document = {
        "basis": basis,
        "edge_order": order,
        "edge_groups": [groups[e] for e in order],
        "label_fields": ["graph_edge_index", "conjugate_data_flip"],
        "response_fields": ["boundary_mark_mask", "local_measured_flag_mask"],
        "spiders": templates,
    }
    return circuit, order, document, summaries


if __name__ == "__main__":
    import argparse
    import json
    import random

    import numpy as np

    from spidercss.utils import load_prep_checks

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("out/stochastic/catalog-lut-scale"))
    parser.add_argument("--codes", nargs="+", default=["9_1_3", "18_2_5", "49_1_5"])
    parser.add_argument("--output", type=Path, default=Path("out/stochastic/modular-faults/graph.csv"))
    args = parser.parse_args()
    result = []
    for code in args.codes:
        meta = json.loads((args.root / code / "logicals-basis.json").read_text())
        matrix = np.array(meta["matrix"], dtype=np.int8)
        basis, _, checks, _, logicals, d = load_prep_checks(code, meta["basis"])
        groups, compile_route = routing.prepare_cat_routing(
            matrix, d, basis=basis, analyze_hook_errors=True, is_perfect_code=code == "7_1_3"
        )
        random.seed(meta["seed"])
        np.random.seed(meta["seed"])
        _, _, document, metrics = graph_check(
            compile_route, {"heuristic": "critical_path_first"}, matrix, basis, checks, logicals, groups
        )
        folder = args.output.parent / "templates"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{code}.json").write_text(
            json.dumps(dict(code=code, route="critical_path_first", **document), indent=2) + "\n"
        )
        print(
            code,
            {
                k: sum(a[k] for a in metrics)
                for k in ("silent", "one_edge", "two_edges", "more_than_two")
            },
            flush=True,
        )
        result.extend(dict(code=code, **r) for r in metrics)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=result[0].keys())
        writer.writeheader()
        writer.writerows(result)
