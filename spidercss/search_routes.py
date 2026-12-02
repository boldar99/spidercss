"""Search legal spider-port orderings using exactly t+1 routed LUT faults."""
import argparse
import csv
import hashlib
import json
import math
import random
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from itertools import islice
from pathlib import Path
from statistics import median

import numpy as np

from spidercss.benchmark import make_benchmark_readout
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import lut_fault_counts
from spidercss.spider_leg_matcher import linearize, port_chains
from spidercss.stochastic_benchmark import _validate_candidate
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, load_prep_checks


METHODS = ("greedy", "anneal", "insertion-greedy", "walk")


def neighbors(state, groups, seen, rng, *, insertions=False):
    swaps, longer = [], []
    for chain_id, chain in enumerate(state):
        for i, (a, b) in enumerate(zip(chain, chain[1:])):
            if a[1] != b[1] or groups[a] == groups[b]:
                swaps.append((chain_id, i, i+1))
        if insertions:
            for i, a in enumerate(chain):
                for j in range(i+2, len(chain)):
                    b = chain[j]
                    if a[1] != b[1] or groups[a] == groups[b]:
                        longer.extend(((chain_id, i, j), (chain_id, j, i)))
    rng.shuffle(swaps)
    if longer:
        rng.shuffle(longer)
        if rng.random() < .5:
            swaps = longer + swaps
        else:
            swaps.extend(longer)
    for chain_id, i, j in swaps:
        chain = state[chain_id]
        changed = list(chain)
        changed.insert(j, changed.pop(i))
        proposal = state[:chain_id] + (tuple(changed),) + state[chain_id+1:]
        if proposal in seen:
            continue
        order = linearize(proposal)
        if order is not None:
            yield proposal, order


def search(start, start_score, groups, evaluate, *, method, seed, budget):
    """Search a fixed basis with a hard budget of distinct scored proposals."""
    if method not in METHODS or budget < 1:
        raise ValueError("Choose a supported search method and a positive evaluation budget.")
    rng = random.Random(seed)
    acceptance_rng = random.Random(seed ^ 0x517CC1B7)
    current = best = start
    scores = {start: start_score}
    exhausted = set()
    trace = []
    restarts = 0
    # Both methods spend the same initial evaluations probing the starting
    # neighborhood. Use observed nonzero changes to set the temperature scale.
    probe_count = min(12, budget // 4)
    for state, order in islice(neighbors(start, groups, scores, rng), probe_count):
        score = scores[state] = evaluate(state, order)
        if score < scores[best]:
            best = state
        trace.append((len(trace)+1, "probe", score, scores[best], False))
    current = best
    changes = [abs(value-start_score) for value in scores.values()
               if math.isfinite(value) and value != start_score]
    temperature = median(changes)/math.log(2) if changes else max(start_score * .001, 1e-9)
    initial_evals = len(trace)
    while len(trace) < budget:
        candidate = next(neighbors(current, groups, scores, rng, insertions=method == "insertion-greedy"), None)
        if candidate is None:
            # Continue from the best previously evaluated feasible state with
            # an unexplored neighborhood. This also escapes strict local minima.
            exhausted.add(current)
            remaining = (s for s, v in scores.items() if s not in exhausted and math.isfinite(v))
            current = min(remaining, key=scores.get, default=None)
            if current is None:
                break
            restarts += 1
            continue
        state, order = candidate
        score = scores[state] = evaluate(state, order)
        delta = score - scores[current]
        accept = delta <= 0 or (method == "walk" and math.isfinite(score))
        if method == "anneal" and not accept and math.isfinite(score):
            progress = (len(trace)-initial_evals) / max(1, budget-initial_evals-1)
            accept = acceptance_rng.random() < math.exp(-delta / (temperature * .01**progress))
        if accept:
            current = state
        if score < scores[best]:
            best = state
        trace.append((len(trace)+1, "walk", score, scores[best], accept))
    return best, scores[best], trace, restarts


def trial(snapshot, output, start_route, routing_seed, budget, methods, seed):
    meta = json.loads(snapshot.read_text())
    code = meta["code"]
    basis, row, checks, _, logicals, distance = load_prep_checks(code, meta["basis"])
    if distance not in (3, 5):
        raise ValueError("The physical fault counter supports distance three and five.")
    weight = (distance-1)//2 + 1
    matrix = np.array(meta["matrix"], dtype=np.int8)
    groups, compile_route = prepare_cat_routing(
        matrix, distance, basis=basis, analyze_hook_errors=True, is_perfect_code=code == "7_1_3")
    decoder = LutDecoder(checks)
    # p sets the benchmark channel locations. The fixed-weight score uses only
    # the Pauli probabilities conditional on a fault at each selected location.
    def assess(circuit):
        _validate_candidate(circuit, basis, row)
        readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
        counts = lut_fault_counts(readout, checks, logicals, decoder, max_faults=weight)
        h = hashlib.sha256(str(readout).encode()).hexdigest()[:16]
        feasible = all(counts[f"lut_faults_{k}"] == 0 for k in range(1, weight))
        return counts[f"lut_faults_{weight}"] if feasible else math.inf, h, counts

    route_seed = meta["seed"] if routing_seed is None else routing_seed
    starts = []
    for route in ([start_route] if start_route else BENCHMARK_ROUTING_HEURISTICS):
        random.seed(route_seed)
        np.random.seed(route_seed)
        circ, order = compile_route(route)
        score, h, _ = assess(circ)
        starts.append((score, route, h, order))
    start_score, route, start_hash, start_order = min(starts, key=lambda s: s[0])
    if not math.isfinite(start_score):
        raise ValueError("Starting routes have logical failures below the requested fault weight.")
    start = port_chains(start_order)
    replay, _ = compile_route(edge_order=linearize(start))
    if assess(replay)[:2] != (start_score, start_hash):
        raise ValueError("The port ordering did not reproduce the selected starting circuit.")
    shared_cache = {}
    def evaluate(state, order):
        if state not in shared_cache:
            circuit, _ = compile_route(edge_order=order)
            shared_cache[state] = assess(circuit)[0]
        return shared_cache[state]

    matrix_hash = hashlib.sha256(matrix.tobytes()).hexdigest()[:16]
    root = output / code / basis / f"{snapshot.parent.name}-{matrix_hash}" / f"{route}-{route_seed}" / f"budget-{budget}"
    for method in methods:
        best, score, trace, restarts = search(start, start_score, groups, evaluate, method=method, seed=seed, budget=budget)
        order = linearize(best)
        circuit, _ = compile_route(edge_order=order)
        replay_score, h, counts = assess(circuit)
        if score != replay_score:
            raise RuntimeError("Replayed result does not match the search score.")
        dest = root / f"{method}-{seed}"
        dest.mkdir(parents=True, exist_ok=True)
        result = dict(code=code, basis=basis, basis_objective=meta["objective"], basis_hash=matrix_hash,
                      method=method, search_seed=seed, budget=budget, evaluations=len(trace),
                      frontier_restarts=restarts, start_route=route, routing_seed=route_seed,
                      fault_weight=weight, start_score=start_score, best_score=score,
                      start_hash=start_hash, best_hash=h, start_edge_order=start_order, best_edge_order=order,
                      lower_weight_rejections=sum(not math.isfinite(t[2]) for t in trace), **counts)
        circuit.to_file(dest / "best.stim")
        with (dest / "trace.csv").open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("evaluation", "phase", "candidate_score", "best_score", "accepted_move"))
            writer.writerows(trace)
        (dest / "result.json").write_text(json.dumps(result, indent=2)+"\n")
        print(f"{code} {meta['objective']} {method} seed {seed}: {start_score:.4f} -> {score:.4f} "
              f"({len(trace)} proposals)", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Saved basis.json from the stochastic benchmark.")
    parser.add_argument("--budget", type=int, default=160, help="Distinct scored proposals per method and seed.")
    parser.add_argument("--methods", choices=METHODS, nargs="+",
                        default=["greedy", "anneal"], help="Greedy swaps, annealed swaps, greedy insertions or a random walk.")
    parser.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2], help="Independent search seeds.")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--start-route", choices=BENCHMARK_ROUTING_HEURISTICS,
                        help="Default: start from the lowest fixed-weight score among all five named heuristics.")
    parser.add_argument("--routing-seed", type=int, help="Seed for the starting heuristic, default from the basis snapshot.")
    parser.add_argument("--output", type=Path, default=Path("out/fault-count-search"))
    args = parser.parse_args(argv)
    if args.budget < 1 or args.workers < 1:
        parser.error("Budget and workers must be positive.")
    if args.routing_seed is not None and not 0 <= args.routing_seed < 2**32:
        parser.error("The routing seed must be an unsigned 32-bit integer.")
    job = partial(trial, args.snapshot, args.output, args.start_route, args.routing_seed,
                  args.budget, list(dict.fromkeys(args.methods)))
    seeds = list(dict.fromkeys(args.seeds))
    if args.workers == 1 or len(seeds) == 1:
        for seed in seeds:
            job(seed)
    else:
        with ProcessPoolExecutor(max_workers=min(args.workers, len(seeds))) as pool:
            list(pool.map(job, seeds))


if __name__ == "__main__":
    main()
