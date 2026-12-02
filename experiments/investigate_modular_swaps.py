"""Compare port-table score changes against fresh Stim propagation on legal swaps."""

import argparse
import csv
import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np

from experiments.modular_faults import CountCache, PortModel, channel
from experiments.trace_port_pairs import labeled_circuit
from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import (
    _lut_masks,
    location_signatures,
    lut_fault_counts,
    lut_rate_bounds,
)
from spidercss.spider_leg_matcher import linearize, port_chains
from spidercss.utils import load_prep_checks


def sample_swaps(order, groups, n, rng, limit):
    chains = port_chains(order)
    cases = defaultdict(list)
    for side, chain in enumerate(chains):
        for j in range(len(chain)):
            for k in range(j + 1, len(chain)):
                if side >= n and groups[chain[j]] != groups[chain[k]]:
                    continue
                name = ("row" if side < n else "column") + ("-adjacent" if k == j + 1 else "-distant")
                cases[name].append((side, j, k))
    for name, indices in cases.items():
        rng.shuffle(indices)
        count = 0
        for side, j, k in indices:
            swapped = list(chains[side])
            swapped[j], swapped[k] = swapped[k], swapped[j]
            proposed = linearize((*chains[:side], tuple(swapped), *chains[side + 1 :]))
            if proposed is not None:
                yield name, side, j, k, proposed
                count += 1
                if count == limit:
                    break


def signature_check(circuit, readout, model, checks, logicals):
    """Match the multiset of per-location Pauli histograms, aligning the flag measurement order."""

    def measured(c):
        return [t.value for op in c.flattened() if op.name in ("M", "MX") for t in op.targets_copy()]

    n = checks.shape[1]
    needle = measured(circuit)
    flags = [needle.index(q) for q in measured(readout)[:-n]]
    full = readout.copy()
    _append_flag_detectors(full, n)
    ns = len(checks)
    smask = (1 << ns) - 1
    flagmask = (1 << len(flags)) - 1

    def convert(raw):
        syn = raw & smask
        logical = raw >> full.num_detectors
        native_flags = (raw >> ns) & flagmask
        out_flags = sum(1 << flags[i] for i in range(len(flags)) if native_flags & (1 << i))
        return syn | (logical << ns) | (out_flags << model.read_bits)

    expected = Counter()
    for _, masks, weights in location_signatures(full):
        expected[tuple(sorted((convert(int(x)), round(15 * w)) for x, w in zip(masks, weights)))] += 1
    actual = Counter(tuple(sorted(channel(loc))) for loc in model.locations)
    if actual != expected:
        raise AssertionError(
            f"Base physical signature disagreement: {list((expected - actual).items())[:2]}"
        )


def test_orders(order, groups, n, limit, walk_length):
    rng = random.Random(17)
    yield from sample_swaps(order, groups, n, rng, limit)
    current = order
    seen = {port_chains(order)}
    for step in range(walk_length):
        choices = [
            case
            for case in sample_swaps(current, groups, n, rng, limit=3)
            if port_chains(case[-1]) not in seen
        ]
        if not choices:
            break
        name, side, j, k, current = rng.choice(choices)
        seen.add(port_chains(current))
        yield f"walk-{step + 1}-{name}", side, j, k, current


def check_code(root, code, family, route, limit, graph, walk_length, finalists):
    snapshot = json.loads((root / code / f"{family}-basis.json").read_text())
    mat = np.array(snapshot["matrix"], dtype=np.int8)
    basis, _, checks, _, logicals, d = load_prep_checks(code, snapshot["basis"])
    weight = (d + 1) // 2
    decoder = LutDecoder(checks)
    _, bad = _lut_masks(checks, logicals, decoder)
    groups, compile_route = prepare_cat_routing(
        mat, d, basis=basis, analyze_hook_errors=True, is_perfect_code=code == "7_1_3"
    )
    random.seed(snapshot["seed"])
    np.random.seed(snapshot["seed"])
    if graph:
        from experiments.spidercat_masks import graph_check

        start = perf_counter()
        original, order, document, _ = graph_check(
            compile_route, {"heuristic": route}, mat, basis, checks, logicals, groups
        )
        model = PortModel.from_tables(document, checks, logicals)
    else:
        original, order, owners = labeled_circuit(compile_route, heuristic=route)
        start = perf_counter()
        model = PortModel(original, owners, mat, basis, checks, logicals, order, groups)
    cache = CountCache(model.locations, bad, weight)
    setup = perf_counter() - start
    ro = make_benchmark_readout(original, basis, checks, logicals, 0.001, 0)
    signature_check(original, ro, model, checks, logicals)

    def reference(ro):
        v = lut_fault_counts(ro, checks, logicals, decoder, max_faults=weight)
        return tuple(round(v[f"lut_faults_{k}"] * 15**k) for k in range(1, weight + 1))

    assert reference(ro) == cache.totals
    rows = []
    reference_readout = ro
    best = cache.totals[-1]
    winner = None
    for name, side, j, k, proposal in test_orders(order, groups, model.row_chains, limit, walk_length):
        begin = perf_counter()
        changes = model.rewire(proposal)
        score = cache.changed(changes)
        cold = perf_counter() - begin
        begin = perf_counter()
        assert cache.changed(model.rewire(proposal)) == score
        warm = perf_counter() - begin
        begin = perf_counter()
        circ, _ = compile_route(edge_order=proposal)
        ro = make_benchmark_readout(circ, basis, checks, logicals, 0.001, 0)
        scored = perf_counter()
        target = reference(ro)
        done = perf_counter()
        if target != score:
            raise AssertionError((code, family, route, name, side, j, k, "model", score, "Stim", target))
        if not any(score[:-1]) and score[-1] < best:
            best = score[-1]
            winner = name, side, j, k, proposal, circ, ro
        rows.append(
            {
                "code": code,
                "family": family,
                "basis": basis,
                "route": route,
                "graph_masks": graph,
                "kind": name,
                "chain": side,
                "first": j,
                "second": k,
                "locations": len(model.locations),
                "changed_locations": len(changes),
                "weight": weight,
                "original": cache.totals[-1] / 15**weight,
                "proposed": score[-1] / 15**weight,
                "proposed_units": score[-1],
                "reference_units": target[-1],
                "lower_units": list(score[:-1]),
                "setup_ms": setup * 1000,
                "delta_ms": cold * 1000,
                "repeated_delta_ms": warm * 1000,
                "reference_ms": (done - scored) * 1000,
                "compile_readout_ms": (scored - begin) * 1000,
            }
        )
    if rows:
        print(
            code,
            family,
            route,
            len(rows),
            "verified;",
            "changed",
            sorted({r["changed_locations"] for r in rows}),
            "median ms",
            *[
                round(median(r[col] for r in rows), 2)
                for col in (
                    "setup_ms",
                    "delta_ms",
                    "repeated_delta_ms",
                    "reference_ms",
                    "compile_readout_ms",
                )
            ],
            flush=True,
        )
    if finalists and winner is not None:
        name, side, j, k, proposal, circ, ro = winner
        dest = finalists / code
        (dest / "circuits").mkdir(parents=True, exist_ok=True)

        def record(prep, readout, units):
            key = hashlib.sha256(str(readout).encode()).hexdigest()[:16]
            prep.to_file(dest / "circuits" / f"{key}.stim")
            return dict(
                hash=key,
                score_units=units,
                score=units / 15**weight,
                **lut_rate_bounds(readout, checks, logicals, decoder),
            )

        data = {
            "code": code,
            "basis": basis,
            "family": family,
            "route": route,
            "seed": snapshot["seed"],
            "checked": len(rows),
            "kind": name,
            "chain": side,
            "first": j,
            "second": k,
            "original_order": order,
            "candidate_order": proposal,
            "original": record(original, reference_readout, cache.totals[-1]),
            "candidate": record(circ, ro, best),
        }
        (dest / f"{family}-{route}.json").write_text(json.dumps(data, indent=2) + "\n")
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codes", nargs="+", default=["9_1_3", "18_2_5", "49_1_5"])
    ap.add_argument("--root", type=Path, default=Path("out/stochastic/catalog-lut-scale"))
    ap.add_argument("--output", type=Path, default=Path("out/stochastic/modular-faults/swaps.csv"))
    ap.add_argument(
        "--cases", type=int, default=4, help="Maximum legal swaps per side and distance class per start."
    )
    ap.add_argument(
        "--graph",
        action="store_true",
        help="Lift each local propagating Pauli from the actual SpiderCat graph masks.",
    )
    ap.add_argument(
        "--finalists", type=Path, help="Save and bound the best verified proposal for each start."
    )
    ap.add_argument(
        "--walk-length",
        type=int,
        default=6,
        help="Verify a sequence of swaps using the original anchor.",
    )
    ap.add_argument("--families", nargs="+", default=["logicals"])
    ap.add_argument("--routes", nargs="+", default=["critical_path_first"])
    args = ap.parse_args()
    if args.cases < 1 or args.walk_length < 0:
        ap.error("Use at least one sampled case and a nonnegative walk length")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    rows = []
    for c in args.codes:
        for family in args.families:
            for route in args.routes:
                rows.extend(
                    check_code(
                        args.root,
                        c,
                        family,
                        route,
                        args.cases,
                        args.graph,
                        args.walk_length,
                        args.finalists,
                    )
                )
    if not rows:
        ap.error("No legal swaps for this selection")
    with args.output.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    main()
