"""Inspect swap gains and search fixed-basis port schedules under LUT decoding."""

import argparse
import csv
import hashlib
import json
import math
import random
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np

from experiments.modular_faults import PortModel
from experiments.port_search_score import FaultOrderObjective, RouteScorer
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import _lut_masks
from spidercss.spider_leg_matcher import linearize, port_chains
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, load_prep_checks

DEFAULT_GUIDE_PROBABILITY = 0.25
DEFAULT_SWAP_WEIGHTS = "gain-impact"
BEAM_METHODS = ("beam", "annealed-beam", "random-beam")
SWAP_WEIGHTS = ("gain", "gain-impact")


def gain_key(state, move):
    # Physical port positions and their current edges identify a directed exchange.
    s, i, j = move
    return move, state[s][i], state[s][j]


class Search:
    def __init__(self, start_order, model, bad, weight, budget, seed, *, fault_orders=1, p=0.001):
        self.model = model
        self.objective = FaultOrderObjective(weight, fault_orders, p)
        self.scorer = RouteScorer(model.locations, bad, self.objective.max_weight)
        self.weight, self.budget = weight, budget
        self.rng = random.Random(seed)
        self.start = port_chains(start_order)
        self.moves = [
            (s, i, j)
            for s, chain in enumerate(self.start)
            for j in range(1, len(chain))
            for i in range(j)
            if s < model.row_chains or model.groups[chain[i]] == model.groups[chain[j]]
        ]
        self.scores = {}
        self.best = self.start
        self.best_value = math.inf
        self.history = {}
        self.score_seconds = 0.0
        self.slot_impacts = None
        self.depths = {self.start: 0}
        self.best_depth = 0
        self.max_depth = 0
        self.start_value = self.evaluate(self.start, start_order)
        if not math.isfinite(self.start_value):
            raise ValueError("Starting circuit fails below the target weight")
        self.start_counts = self.best_counts

    @property
    def evaluations(self):
        return len(self.scores) - 1

    def evaluate(self, state, order, depth=0):
        if state in self.scores:
            return self.scores[state]
        begin = perf_counter()
        counts = self.scorer.count(self.model.rewire(order))
        self.score_seconds += perf_counter() - begin
        value = self.objective.score(counts)
        self.scores[state] = value
        self.max_depth = max(depth, self.max_depth)
        if value < self.best_value:
            self.best, self.best_value, self.best_depth = state, value, depth
            self.best_counts = counts
        used = self.evaluations
        if used in (160, 640, 1024, 4096, 16384, self.budget):
            self.history[used] = self.best_value if math.isfinite(self.best_value) else None
        return value

    def try_move(self, state, move):
        s, i, j = move
        chain = list(state[s])
        chain[i], chain[j] = chain[j], chain[i]
        new = state[:s] + (tuple(chain),) + state[s + 1 :]
        if new in self.scores:
            return None
        order = linearize(new)
        if order is None:
            return None
        depth = self.depths[state] + 1
        self.depths[new] = depth
        value = self.evaluate(new, order, depth)
        if self.gains is not None:
            key = gain_key(state, move)
            delta = value - self.scores[state]
            previous = self.gains.get(key)
            self.predictions["scored"] += 1
            self.predictions["improving"] += int(delta < 0)
            if previous is not None:
                self.predictions["known"] += 1
                self.predictions["exact"] += int(previous == delta)
                self.predictions["predicted_improving"] += int(previous < 0)
                self.predictions["confirmed_improving"] += int(previous < 0 and delta < 0)
            if math.isfinite(value):
                self.gains[key] = delta
                self.gains[gain_key(new, move)] = -delta
                if self.slot_impacts is not None:
                    total, count = self.slot_impacts.get(move, (0, 0))
                    self.slot_impacts[move] = (total + abs(delta), count + 1)
            else:
                self.gains.pop(key, None)
        return new, value

    def step(self, state):
        # Lazy Fisher-Yates keeps the annealing proposal stream reproducible.
        moved = {}
        for last in range(len(self.moves) - 1, -1, -1):
            pos = self.rng.randrange(last + 1)
            move = self.moves[moved.get(pos, pos)]
            moved[pos] = moved.get(last, last)
            trial = self.try_move(state, move)
            if trial is not None:
                return trial
        return None

    def draw_weighted(self, state, weighted_moves):
        # Exponential clocks sample without replacement in proportion to weight.
        # Skipping a cyclic or already scored exchange preserves the relative
        # probabilities of all eligible exchanges.
        priorities = sorted((self.rng.expovariate(weight), move) for move, weight in weighted_moves)
        for _, move in priorities:
            trial = self.try_move(state, move)
            if trial is not None:
                return trial
        return None

    def weighted_step(self, state, guide_probability):
        if self.rng.random() >= guide_probability:
            return self.step(state)
        reductions = ((m, -self.gains.get(gain_key(state, m), 0)) for m in self.moves)
        trial = self.draw_weighted(state, ((m, w) for m, w in reductions if w > 0))
        if trial is not None:
            self.predictions["weighted_proposals"] += 1
            return trial
        if self.slot_impacts:
            impacts = (
                (move, math.sqrt(total / n)) for move, (total, n) in self.slot_impacts.items() if total
            )
            trial = self.draw_weighted(state, impacts)
            if trial is not None:
                self.predictions["impact_proposals"] += 1
                return trial
        return self.step(state)

    def run(
        self,
        method,
        width=4,
        fanout=8,
        guide_probability=DEFAULT_GUIDE_PROBABILITY,
        swap_weights=DEFAULT_SWAP_WEIGHTS,
    ):
        if method == "weighted-sa" and (
            not 0 <= guide_probability <= 1 or swap_weights not in SWAP_WEIGHTS
        ):
            raise ValueError("Weighted SA requires a guide probability in [0, 1] and a known weight rule")
        self.gains = {} if method == "weighted-sa" or method in BEAM_METHODS else None
        self.slot_impacts = {} if method == "weighted-sa" and swap_weights == "gain-impact" else None
        self.predictions = Counter()
        if method == "swaps":
            self.sweep()
            return
        # Give the multi-step methods the same first probes for each seed.
        diffs = []
        for _ in range(min(24, self.budget // 4)):
            trial = self.step(self.start)
            if trial is None:
                break
            value = trial[1]
            if math.isfinite(value) and value != self.start_value:
                diffs.append(abs(value - self.start_value))
        scale = median(diffs) if diffs else max(1, self.start_value * 0.001)
        if method in ("sa", "weighted-sa"):
            self.anneal(scale, guide_probability if method == "weighted-sa" else 0.0)
        elif method in BEAM_METHODS:
            self.beam(
                width,
                fanout,
                guided=method != "random-beam",
                scale=scale if method == "annealed-beam" else 0,
            )
        else:
            raise ValueError(method)

    def anneal(self, scale, guide_probability):
        current = self.best
        exhausted = set()
        while self.evaluations < self.budget:
            trial = (
                self.weighted_step(current, guide_probability)
                if guide_probability
                else self.step(current)
            )
            if trial is None:
                exhausted.add(current)
                current = min(
                    (s for s, v in self.scores.items() if math.isfinite(v) and s not in exhausted),
                    key=self.scores.get,
                    default=None,
                )
                if current is None:
                    break
                continue
            new, value = trial
            delta = value - self.scores[current]
            temperature = self.temperature(scale)
            if delta <= 0 or self.rng.random() < math.exp(-delta / temperature):
                current = new

    def sweep(self):
        """Record exact one-swap deltas from the supplied starting circuit."""
        self.swap_rows = []
        moves = self.moves.copy()
        self.rng.shuffle(moves)
        for move in moves:
            trial = self.try_move(self.start, move)
            if trial is None:
                continue
            _, value = trial
            spider, i, j = move
            first, second = self.start[spider][i], self.start[spider][j]
            row = spider < self.model.row_chains
            eligible = math.isfinite(value)
            self.swap_rows.append(
                {
                    "side": "row" if row else "column",
                    "spider": first[0 if row else 1],
                    "port_i": i,
                    "port_j": j,
                    "first_edge": first,
                    "second_edge": second,
                    "eligible": eligible,
                    "delta_units": value - self.start_value if eligible else None,
                    "delta": (value - self.start_value) / self.objective.divisor if eligible else None,
                }
            )
            if len(self.swap_rows) == self.budget:
                break
        self.swap_rows.sort(key=lambda r: (not r["eligible"], r["delta_units"] or 0))

    def temperature(self, scale):
        return scale / math.log(2) * 0.01 ** (self.evaluations / self.budget)

    def survivors(self, children, width, scale):
        self.rng.shuffle(children)
        children.sort(key=lambda t: t[1])
        if not scale or len(children) <= width:
            return [state for state, _ in children[:width]]
        # Retain the best child. Sample the other slots without replacement by
        # their exact scores; subtract the current minimum to avoid underflow
        # of every weight when the first child has already been removed.
        frontier = [children.pop(0)[0]]
        temperature = self.temperature(scale)
        for _ in range(width - 1):
            best = children[0][1]
            weights = [math.exp((best - value) / temperature) for _, value in children]
            index = self.rng.choices(range(len(children)), weights=weights)[0]
            frontier.append(children.pop(index)[0])
        return frontier

    def beam(self, width, fanout, *, guided, scale):
        frontier = [self.best]
        exhausted = set()
        while self.evaluations < self.budget and frontier:
            children = []
            for state in frontier:
                moves = self.moves.copy()
                self.rng.shuffle(moves)
                random_moves = iter(moves)
                ranked = random_moves
                if guided:
                    ranked = iter(sorted(moves, key=lambda m: self.gains.get(gain_key(state, m), 0)))
                for k in range(fanout):
                    if self.evaluations >= self.budget:
                        break
                    # Preserve exploration for unseen swaps and stale predictions.
                    source = random_moves if guided and k % 4 == 3 else ranked
                    for move in source:
                        trial = self.try_move(state, move)
                        if trial is not None:
                            break
                    else:
                        exhausted.add(state)
                        break
                    if math.isfinite(trial[1]):
                        children.append(trial)
            frontier = self.survivors(children, width, scale)
            if not frontier and self.evaluations < self.budget:
                # A small or constrained neighborhood can run out of unseen children.
                remaining = (s for s, v in self.scores.items() if s not in exhausted and math.isfinite(v))
                frontier = sorted(remaining, key=self.scores.get)[:width]


def run_trial(job, guide_probability=DEFAULT_GUIDE_PROBABILITY, swap_weights=DEFAULT_SWAP_WEIGHTS,
              fault_orders="1", p=0.001, finalists=1):
    from experiments.spidercat_masks import graph_check

    code, family, route, seed, method, budget, root, dest, start_path, width, fanout = job
    snap = json.loads((root / code / f"{family}-basis.json").read_text())
    basis, _, h, _, l, d = load_prep_checks(code, snap["basis"])
    weight = (d + 1) // 2
    if weight not in (2, 3, 4) or d > 7:
        raise ValueError("Select a distance from 3 through 7")
    if len(h) + len(l) > 20:
        raise ValueError(
            f"{code} needs {len(h) + len(l)} readout bits; this dense decoder scorer supports 20"
        )
    bad = _lut_masks(h, l, LutDecoder(h, max_decodable_weight=(d - 1) // 2 if d % 2 == 0 else None))[1]
    mat = np.array(snap["matrix"], dtype=np.int8)
    groups, compile_route = prepare_cat_routing(
        mat, d, basis=basis, analyze_hook_errors=True, is_perfect_code=code in ("7_1_3", "23_1_7")
    )
    random.seed(snap["seed"])
    np.random.seed(snap["seed"])
    opts = {"heuristic": route}
    expected_hash = None
    if start_path is not None:
        record = json.loads(start_path.read_text())
        route = record["route"]
        expected_hash = record.get("best_stim_hash")
        order_key = "best_order" if "best_order" in record else "candidate_order"
        opts = {"edge_order": tuple(map(tuple, record[order_key]))}
    before = perf_counter()
    circ, order, doc, _ = graph_check(compile_route, opts, mat, basis, h, l, groups)
    start_hash = hashlib.sha256(str(circ).encode()).hexdigest()[:16]
    if expected_hash is not None and expected_hash != start_hash:
        raise ValueError(
            "Saved winner differs from the circuit built with this basis snapshot and compiler"
        )
    model = PortModel.from_tables(doc, h, l)
    orders = (2 if d <= 5 else 1) if fault_orders == "auto" else int(fault_orders)
    search = Search(order, model, bad, weight, budget, seed, fault_orders=orders, p=p)
    start = perf_counter()
    search.score_seconds = 0.0
    search.run(method, width, fanout, guide_probability, swap_weights)
    elapsed = perf_counter() - start
    best_order = linearize(search.best)
    data = dict(
        code=code,
        basis=basis,
        family=family,
        route=route,
        search_seed=seed,
        method=method,
        budget=budget,
        evaluations=search.evaluations,
        lower_weight_rejections=sum(not math.isfinite(v) for v in search.scores.values()),
        fault_weight=weight,
        start_units=search.start_counts[weight - 1],
        best_units=search.best_counts[weight - 1],
        fault_orders=orders,
        physical_error_rate=p,
        start_units_by_weight=search.start_counts,
        best_units_by_weight=search.best_counts,
        start_score_units=search.start_value,
        best_score_units=search.best_value,
        score_divisor=search.objective.divisor,
        best_by_budget=search.history,
        best_depth=search.best_depth,
        max_depth=search.max_depth,
        start_order=order,
        best_order=best_order,
        elapsed_seconds=elapsed,
        scoring_seconds=search.score_seconds,
        setup_seconds=start - before,
    )
    method_label = method
    if method in BEAM_METHODS:
        data.update(beam_width=width, fanout=fanout)
        method_label = f"{method}-w{width}-f{fanout}"
    if method == "weighted-sa":
        data["guide_probability"] = guide_probability
        data["swap_weights"] = swap_weights
        method_label = f"{method}-{swap_weights}-p{guide_probability}"
    if orders > 1 or p != 0.001:
        method_label += f"-k{orders}-p{p}"
    if search.gains is not None:
        data["predictions"] = dict(search.predictions)
    start_label = route
    if start_path is not None:
        data["start_record"] = str(start_path)
        start_label = f"{route}-{start_hash}"
    folder = dest / code / family / start_label / f"budget-{budget}" / f"{method_label}-{seed}"
    folder.mkdir(parents=True, exist_ok=True)
    if method == "swaps":
        with (folder / "swaps.csv").open("w", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "side",
                    "spider",
                    "port_i",
                    "port_j",
                    "first_edge",
                    "second_edge",
                    "eligible",
                    "delta_units",
                    "delta",
                ],
            )
            writer.writeheader()
            writer.writerows(search.swap_rows)
    for label, stim_circuit in [("start", circ), ("best", compile_route(edge_order=best_order)[0])]:
        stim_circuit.to_file(folder / f"{label}.stim")
        data[f"{label}_stim_hash"] = hashlib.sha256(str(stim_circuit).encode()).hexdigest()[:16]
    if finalists > 1:
        # Break equal proxy scores reproducibly without changing the search trajectory.
        rng = random.Random(seed)
        ranked = sorted((score, rng.random(), state) for state, score in search.scores.items()
                        if math.isfinite(score) and state not in (search.start, search.best))
        data["alternatives"] = []
        for i, (score, _, state) in enumerate(ranked[:finalists - 1], start=1):
            order = linearize(state)
            candidate = compile_route(edge_order=order)[0]
            name = f"alternative-{i}.stim"
            candidate.to_file(folder / name)
            data["alternatives"].append(dict(file=name, order=order, score_units=score,
                                             depth=search.depths[state],
                                             stim_hash=hashlib.sha256(str(candidate).encode()).hexdigest()[:16]))
    data["finalist_limit"] = finalists
    (folder / "result.json").write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    print(
        f"{code} {method}:{seed} {data['evaluations']} schedules, "
        f"{search.start_value / search.objective.divisor:.3f} -> "
        f"{search.best_value / search.objective.divisor:.3f}, {elapsed:.1f}s",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codes", nargs="+", required=True)
    parser.add_argument("--family", choices=["cnot", "logicals"], default="logicals")
    route_group = parser.add_mutually_exclusive_group()
    route_group.add_argument("--route", default="earliest_start_first")
    route_group.add_argument("--all-routes", action="store_true",
                             help="Give each of the five benchmark heuristics its own search.")
    parser.add_argument("--finalists", type=int, default=1,
                        help="Retain this many low-score schedules per trial, plus the starting circuit.")
    parser.add_argument(
        "--start-record", type=Path, help="Start at the winner of a saved search or neighborhood run."
    )
    parser.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2, 3, 4])
    parser.add_argument(
        "--methods",
        choices=["sa", "weighted-sa", *BEAM_METHODS, "swaps"],
        nargs="+",
        default=["sa"],
    )
    parser.add_argument(
        "--budget",
        type=int,
        default=4096,
        help="Distinct port schedules per trial, excluding the starting route.",
    )
    parser.add_argument("--beam-width", type=int, default=4, help="Schedules kept per beam layer.")
    parser.add_argument(
        "--fanout",
        type=int,
        default=8,
        help="Exact swap evaluations per beam parent.",
    )
    parser.add_argument(
        "--guide-probability",
        type=float,
        default=DEFAULT_GUIDE_PROBABILITY,
        help="Chance that weighted-sa first samples a predicted improvement, proportional to its size.",
    )
    parser.add_argument(
        "--swap-weights",
        choices=SWAP_WEIGHTS,
        default=DEFAULT_SWAP_WEIGHTS,
        help="Use directed swap gains alone or fall back to measured slot sensitivity.",
    )
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--fault-orders", choices=["1", "2", "auto"], default="1",
                        help="Number of fault weights starting at t+1. Auto uses 2 for d<=5, then 1.")
    parser.add_argument("--p", type=float, default=0.001, help="Uniform operation fault probability.")
    parser.add_argument("--root", type=Path, default=Path("out/stochastic/catalog-lut-scale"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 0 < args.p < 1:
        parser.error("--p must be between zero and one")
    if min(args.budget, args.workers, args.beam_width, args.fanout, args.finalists) < 1 or (
        args.start_record and (len(args.codes) != 1 or args.all_routes)
    ):
        parser.error(
            "Budget, worker count, width, fanout and finalist count must be positive. "
            "A saved start requires one code and is incompatible with --all-routes."
        )
    if not 0.0 <= args.guide_probability <= 1.0:
        parser.error("--guide-probability must be between 0 and 1")
    if args.start_record:
        meta = json.loads(args.start_record.read_text())
        if meta["code"] != args.codes[0] or meta["family"] != args.family:
            parser.error("Starting record must match the selected code and basis family")
    jobs = [
        (
            code,
            args.family,
            route,
            seed,
            method,
            args.budget,
            args.root,
            args.output,
            args.start_record,
            args.beam_width,
            args.fanout,
        )
        for code in args.codes
        for route in (BENCHMARK_ROUTING_HEURISTICS if args.all_routes else (args.route,))
        for seed in args.seeds
        for method in args.methods
    ]
    run = partial(run_trial, guide_probability=args.guide_probability, swap_weights=args.swap_weights,
                  fault_orders=args.fault_orders, p=args.p, finalists=args.finalists)
    if args.workers == 1:
        for job in jobs:
            run(job)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(run, jobs))


if __name__ == "__main__":
    main()
