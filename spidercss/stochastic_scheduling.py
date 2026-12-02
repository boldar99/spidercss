"""Select a fault-tolerant SpiderCSS schedule by its conditional LUT error rate."""

import argparse
import heapq
import json
import math
import random
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

import galois
import numpy as np
import stim

from spidercss.optimize_parity_matrix import cnot_cost, has_unique_ones_property
from spidercss.stim_utils import explode_circuit


def pivot_bases(matrix, distance, limit):
    """Choose low-CNOT neighboring row bases obtained by one binary pivot exchange.

    Clearing a non-pivot column with one of its incident rows is an invertible
    change of generators. The remaining rows keep their original pivot columns.
    """
    matrix = np.asarray(matrix)
    if (
        limit < 0
        or matrix.ndim != 2
        or not np.isin(matrix, [0, 1]).all()
        or not has_unique_ones_property(matrix)
    ):
        raise ValueError(
            "Expected a binary matrix with a pivot in every row and a nonnegative limit."
        )
    if not limit:
        return []
    matrix = matrix.astype(np.uint8, copy=False)
    options = {}
    for column in np.flatnonzero(matrix.sum(axis=0) > 1):
        rows = np.flatnonzero(matrix[:, column])
        for pivot in rows:
            other = matrix.copy()
            other[rows[rows != pivot]] ^= matrix[pivot]
            key = other.tobytes()
            if key not in options:
                options[key] = (
                    cnot_cost(other, (distance - 1) // 2),
                    int(column),
                    int(pivot),
                    other,
                )
    return [
        entry[-1] for entry in sorted(options.values(), key=lambda x: x[:3])[:limit]
    ]


def _retime_block(ops, policy, n_data):
    # Every wire keeps its operation order. An extra chain preserves the record
    # indices of all measurements, including those referenced by later detectors.
    last = {}
    last_measure = None
    children = [[] for _ in ops]
    degree = []
    touches_data = []
    for i, op in enumerate(ops):
        qubits = [q.value for q in op.targets_copy()]
        parents = {last[q] for q in qubits if q in last}
        if stim.gate_data(op.name).produces_measurements:
            if last_measure is not None:
                parents.add(last_measure)
            last_measure = i
        for p in parents:
            children[p].append(i)
        degree.append(len(parents))
        last.update(dict.fromkeys(qubits, i))
        touches_data.append(any(q < n_data for q in qubits))
    remaining = [0] * len(ops)
    for i in reversed(range(len(ops))):
        remaining[i] = 1 + max((remaining[j] for j in children[i]), default=0)

    def priority(i):
        if policy == "ancillas-first":
            return touches_data[i], -remaining[i], i
        if policy == "critical-path":
            return -remaining[i], i
        return (-i,)

    ready = [(priority(i), i) for i, d in enumerate(degree) if d == 0]
    heapq.heapify(ready)
    result = stim.Circuit()
    while ready:
        _, i = heapq.heappop(ready)
        result.append(ops[i])
        for j in children[i]:
            degree[j] -= 1
            if degree[j] == 0:
                heapq.heappush(ready, (priority(j), j))
    return result


RETIMINGS = ("critical-path", "ancillas-first", "reverse-ready")


def retime(circuit, n_data, policy):
    """Reschedule disjoint physical operations, preserving gates and measurement records.

    Ticks, annotations, feedback and other non-preparation instructions are
    barriers. Retiming leaves the gate-only noisy channel invariant and can
    change where the idle-noise channel acts in the serial-CNOT benchmark.
    """
    if policy not in RETIMINGS or not 0 < n_data <= circuit.num_qubits:
        raise ValueError("Choose a supported retiming policy and valid data width.")
    result = stim.Circuit()
    block = stim.Circuit()
    for op in circuit:
        if (
            isinstance(op, stim.CircuitInstruction)
            and op.name in {"R", "RX", "H", "CX", "M", "MX", "MR"}
            and not op.gate_args_copy()
            and not getattr(op, "tag", "")
            and all(
                t.is_qubit_target and not t.is_inverted_result_target
                for t in op.targets_copy()
            )
        ):
            block.append(op)
        else:
            if len(block):
                result += _retime_block(explode_circuit(block), policy, n_data)
                block.clear()
            result.append(op)
    if len(block):
        result += _retime_block(explode_circuit(block), policy, n_data)
    return result


def cnot_orders(circuit, *, reach=2, limit=None, rng=None):
    """Move a CNOT across commuting gates to change a shared wire's fault propagation."""
    if reach < 1:
        raise ValueError("reach must be positive.")
    ops = []
    for op in circuit:
        if (
            isinstance(op, stim.CircuitInstruction)
            and op.name == "CX"
            and not getattr(op, "tag", "")
            and all(t.is_qubit_target for t in op.targets_copy())
        ):
            targets = op.targets_copy()
            ops.extend(
                stim.CircuitInstruction("CX", targets[i : i + 2])
                for i in range(0, len(targets), 2)
            )
        else:
            ops.append(op)
    args = []
    for op in ops:
        if (
            isinstance(op, stim.CircuitInstruction)
            and not getattr(op, "tag", "")
            and not op.gate_args_copy()
            and op.name in {"R", "RX", "H", "M", "MX", "MR", "CX"}
            and all(t.is_qubit_target for t in op.targets_copy())
        ):
            args.append(tuple(t.value for t in op.targets_copy()))
        else:
            args.append(None)
    moves = []
    for i, op in enumerate(ops):
        if args[i] is None or op.name != "CX":
            continue
        control, target = args[i]
        for direction in (-1, 1):
            shared = 0
            for j in range(i + direction, len(ops) if direction > 0 else -1, direction):
                other = args[j]
                if other is None:
                    break
                if control not in other and target not in other:
                    continue
                if ops[j].name != "CX" or control == other[1] or target == other[0]:
                    break
                if other == args[i]:
                    continue
                moves.append((i, j))
                shared += 1
                if shared == reach:
                    break
    if limit is not None and len(moves) > limit:
        moves = (rng if rng is not None else random.Random(0)).sample(moves, limit)
    for i, j in moves:
        reordered = ops.copy()
        reordered.insert(j, reordered.pop(i))
        result = stim.Circuit()
        for instruction in reordered:
            result.append(instruction)
        yield result


@dataclass
class ScheduleResult:
    circuit: stim.Circuit
    ler_low: float
    ler_high: float
    evaluations: int
    accepted_moves: int


def _refine(circuit, n_data, evaluate, feasible, *, memory, rounds, neighbors, seed):
    """Choose a downhill move only when probability bounds separate."""
    rng = random.Random(seed)
    current = circuit
    bounds = evaluate(current)
    seen = {str(current)}
    accepted_moves = 0
    for _ in range(rounds):
        proposals = cnot_orders(current, limit=neighbors, rng=rng)
        if memory:
            proposals = chain(
                (retime(current, n_data, policy) for policy in RETIMINGS), proposals
            )
        improving = []
        for candidate in proposals:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            lo, hi = evaluate(candidate)
            if hi < bounds[0] and not math.isclose(
                hi, bounds[0], rel_tol=1e-10, abs_tol=0
            ):
                improving.append((hi, lo, candidate))
        for hi, lo, candidate in sorted(improving, key=lambda item: item[0]):
            if feasible(candidate):
                bounds = lo, hi
                current = candidate
                accepted_moves += 1
                break
        else:
            break
    return ScheduleResult(current, *bounds, len(seen), accepted_moves)


def optimize_stochastic_schedule(
    code,
    matrices,
    *,
    basis=None,
    p=0.001,
    p_mem=0,
    pivots=3,
    rounds=2,
    neighbors=24,
    max_states=4096,
    seed=0,
    incumbents=(),
):
    """Compile five SpiderCSS starts per distinct row basis and refine a target-noise winner.

    matrices contains SpiderCSS graph-state bases for the requested code. Each
    incumbent is a previously compiled preparation for that code. The first
    eligible incumbent is kept when a proposed gain is within the score bounds.
    max_states is the probability-state budget per event, used to resolve
    closer LER comparisons at the cost of additional scoring time.
    """
    from spidercss.benchmark import make_benchmark_readout
    from spidercss.cat_at_origin import prepare_cat_routing
    from spidercss.lut_decoder import LutDecoder
    from spidercss.lut_route_scoring import (
        conditional_lut_bounds,
        passes_lut_fault_check,
    )
    from spidercss.stochastic_benchmark import _validate_candidate
    from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, load_prep_checks

    basis, rows, h, _, l, d = load_prep_checks(code, basis)
    if not 3 <= d <= 7 or len(h) + len(l) > 20:
        raise ValueError("Use distances 3 through 7 with at most 20 readout bits.")
    if not 0 <= p <= 1 or not 0 <= p_mem <= 1 or min(pivots, rounds, neighbors) < 0:
        raise ValueError(
            "Use valid low-noise probabilities and nonnegative search budgets."
        )
    t = (d - 1) // 2
    decoder = LutDecoder(h, max_decodable_weight=t if d % 2 == 0 else None)

    def readout(circ):
        return make_benchmark_readout(circ, basis, h, l, p, p_mem)

    cache = {}

    def evaluate(circ):
        k = str(circ)
        if k not in cache:
            score = conditional_lut_bounds(
                readout(circ), h, l, decoder, max_states=max_states
            )
            cache[k] = score["lut_ler_low"], score["lut_ler_high"]
        return cache[k]

    def feasible(circ):
        # At p=0 the scorer sees a noiseless preparation. Keep the physical
        # gate-fault check meaningful at that endpoint as well.
        noisy = (
            readout(circ)
            if p
            else make_benchmark_readout(circ, basis, h, l, 0.001, p_mem)
        )
        return passes_lut_fault_check(noisy, h, l, decoder, t)

    # Check that every proposed basis generates the same stabilizer row space.
    gf = galois.GF(2)
    row_space = gf(rows).row_space()
    starts = {}
    for circ in incumbents:
        _validate_candidate(circ, basis, rows)
        starts.setdefault(str(circ), circ)
    originals = tuple(starts.values())
    families = [originals]
    seen = set()
    for matrix in matrices:
        matrix = np.asarray(matrix)
        if (
            matrix.ndim != 2
            or matrix.shape[1] != rows.shape[1]
            or not np.isin(matrix, [0, 1]).all()
        ):
            raise ValueError("Invalid binary row basis dimensions.")
        matrix = matrix.astype(np.uint8, copy=False)
        if not np.array_equal(gf(matrix).row_space(), row_space):
            raise ValueError(
                "Row basis does not generate the requested preparation stabilizers."
            )
        for mat in (matrix, *pivot_bases(matrix, d, pivots)):
            key = mat.astype(np.uint8).tobytes()
            if key in seen:
                continue
            seen.add(key)
            _, compile_route = prepare_cat_routing(
                mat,
                d,
                basis=basis,
                analyze_hook_errors=True,
                is_perfect_code=code in ("7_1_3", "23_1_7"),
            )
            generated = []
            for route in BENCHMARK_ROUTING_HEURISTICS:
                circ, _ = compile_route(route, rng=random.Random(seed))
                starts.setdefault(str(circ), circ)
                generated.append(circ)
            families.append(generated)
    if not starts:
        raise ValueError(
            "Supply at least one SpiderCSS row basis or incumbent circuit."
        )
    if p_mem:
        # Give every basis a timing trial before comparing bases.
        for family in families:
            for circ in sorted(family, key=lambda circ: evaluate(circ)[1])[:3]:
                for policy in RETIMINGS:
                    candidate = retime(circ, h.shape[1], policy)
                    starts.setdefault(str(candidate), candidate)
    ranked = sorted(starts.values(), key=lambda circ: evaluate(circ)[1])
    first = next((circ for circ in originals if feasible(circ)), None)
    for circ in ranked:
        if first is not None and evaluate(circ)[1] >= evaluate(first)[0] * (1 - 1e-10):
            break
        if feasible(circ):
            first = circ
            break
    if first is None:
        raise ValueError(
            "No candidate passed the physical-fault check through t faults."
        )
    result = _refine(
        first,
        h.shape[1],
        evaluate,
        feasible,
        memory=bool(p_mem),
        rounds=rounds,
        neighbors=neighbors,
        seed=seed,
    )
    result.evaluations = len(cache)
    return result


def main(argv=None):
    """Refine saved SpiderCSS bases and schedules under one benchmark noise model."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument(
        "snapshots",
        nargs="+",
        type=Path,
        help="Saved row-basis JSON files for one code and preparation basis.",
    )
    parser.add_argument(
        "--incumbent",
        nargs="+",
        type=Path,
        default=[],
        help="Existing Stim preparations, preferred baseline first.",
    )
    parser.add_argument("--p", type=float, default=0.001)
    parser.add_argument("--p-mem", type=float, default=0)
    parser.add_argument("--pivots", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--neighbors", type=int, default=24)
    parser.add_argument(
        "--max-states",
        type=int,
        default=4096,
        help="Probability states retained at each flag event while bounding LER.",
    )
    parser.add_argument(
        "--seed", type=int, help="Defaults to the first snapshot's routing seed."
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Destination for the selected preparation (.stim).",
    )
    args = parser.parse_args(argv)
    snapshots = [json.loads(path.read_text()) for path in args.snapshots]
    code, basis = snapshots[0]["code"], snapshots[0]["basis"]
    if any((s["code"], s["basis"]) != (code, basis) for s in snapshots):
        parser.error("all snapshots must describe the same code and preparation basis")
    result = optimize_stochastic_schedule(
        code,
        [s["matrix"] for s in snapshots],
        basis=basis,
        p=args.p,
        p_mem=args.p_mem,
        pivots=args.pivots,
        rounds=args.rounds,
        neighbors=args.neighbors,
        max_states=args.max_states,
        seed=snapshots[0]["seed"] if args.seed is None else args.seed,
        incumbents=[stim.Circuit.from_file(path) for path in args.incumbent],
    )
    args.output.parent.mkdir(exist_ok=True, parents=True)
    result.circuit.to_file(args.output)
    print(
        f"{code} {basis}  {result.evaluations} scored preparations  "
        f"[{1e9 * result.ler_low:.8g}, {1e9 * result.ler_high:.8g}] logical failures per billion accepted shots"
    )


if __name__ == "__main__":
    main()
