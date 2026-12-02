"""Rank routes on a fixed CSS basis by conditional logical error rate."""

import argparse
import csv
import hashlib
import json
import math
from time import perf_counter
from pathlib import Path

import numpy as np
import stim

from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.hook_errors import characterize_stabilizer_splits
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import location_signatures, lut_fault_counts, lut_rate_bounds
from spidercss.stochastic_benchmark import _validate_candidate, route_basis
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, get_conj_M, load_prep_checks


def score_readout(readout, checks, logicals, decoder):
    """Sum fault probabilities and weighted one-, two- and three-location configurations.

    Input uses make_benchmark_readout's final syndrome detectors and observables.
    Fault counts are weighted by Pauli outcome conditional on a fault at each location.
    """
    circuit = readout.copy()
    n_syndrome = circuit.num_detectors
    _append_flag_detectors(circuit, checks.shape[1])
    n_det = circuit.num_detectors
    n_bits = n_det + circuit.num_observables
    if n_bits > 16:
        raise ValueError(f"Exact route scoring uses 2**{n_bits} states. This small-code runner supports up to 16 bits.")
    states = np.arange(1 << n_bits)
    # Last row tracks probability at the physical p. Rows 0..3 sum outcomes
    # with exactly k distinct faulty locations, independent of p.
    mass = np.zeros((5, len(states)))
    mass[0, 0] = mass[4, 0] = 1
    for p, masks, weights in location_signatures(circuit):
        flipped = np.zeros_like(mass)
        for mask, weight in zip(masks, weights):
            flipped += weight * mass[:, states ^ mask]
        mass[1:4] += flipped[:3]
        mass[4] = (1-p) * mass[4] + p * flipped[4]

    syndrome_ids = np.arange(1 << n_syndrome)
    syndrome_bits = ((syndrome_ids[:, None] >> np.arange(n_syndrome)) & 1).astype(np.uint8)
    correction, valid = decoder.batch_decode_z(syndrome_bits)
    correction_masks = ((correction.astype(np.uint8) @ logicals.T) % 2) @ (1 << np.arange(len(logicals)))
    syndrome = states & ((1 << n_syndrome) - 1)
    detectors = states & ((1 << n_det) - 1)
    logical = states >> n_det
    lut_accepted = ((detectors >> n_syndrome) == 0) & valid[syndrome]
    post_accepted = detectors == 0
    metrics = {}
    for policy, accepted, failed in [
        ("lut", lut_accepted, logical != correction_masks[syndrome]),
        ("postselect", post_accepted, logical != 0),
    ]:
        bad_mass = mass[:, accepted & failed].sum(axis=1)
        acceptance = mass[4, accepted].sum()
        metrics[f"{policy}_acceptance"] = acceptance
        metrics[f"{policy}_ler"] = bad_mass[4]/acceptance if acceptance else math.nan
        for k in (1, 2, 3):
            metrics[f"{policy}_faults_{k}"] = bad_mass[k]
    return metrics


def rank_basis(snapshot, output, p, restarts, *, lut_only=False, projection_bits=14):
    meta = json.loads(snapshot.read_text())
    code = meta["code"]
    basis, row, checks, _, logicals, distance = load_prep_checks(code, meta["basis"])
    if distance != 3 and not (distance == 5 and lut_only):
        raise ValueError("Use distance three, or --lut-only for distance five.")
    matrix = np.array(meta["matrix"], dtype=np.int8)
    hooks = characterize_stabilizer_splits(get_conj_M(matrix))
    decoder = LutDecoder(checks)
    output.mkdir(parents=True, exist_ok=True)
    seeds = [meta["seed"]] + [s if s < meta["seed"] else s+1 for s in range(restarts)]
    cache, best, records = {}, {}, []
    for seed in seeds:
        for route in BENCHMARK_ROUTING_HEURISTICS:
            saved = snapshot.parent / f"{route}.stim"
            if seed == meta["seed"] and saved.exists():
                circuit = stim.Circuit.from_file(saved)
            else:
                circuit = route_basis(code, basis, matrix, distance, route, seed, hooks)
            key = str(circuit)
            if key not in cache:
                _validate_candidate(circuit, basis, row)
                readout = make_benchmark_readout(circuit, basis, checks, logicals, p, 0)
                h = hashlib.sha256(str(readout).encode()).hexdigest()[:16]
                if lut_only:
                    start = perf_counter()
                    metrics = lut_fault_counts(readout, checks, logicals, decoder)
                    middle = perf_counter()
                    metrics.update(lut_rate_bounds(readout, checks, logicals, decoder, projection_bits=projection_bits))
                    metrics["projection_bits"] = projection_bits
                    metrics.update(count_seconds=middle-start, bound_seconds=perf_counter()-middle)
                else:
                    metrics = score_readout(readout, checks, logicals, decoder)
                cache[key] = h, metrics
            h, metrics = cache[key]
            record = dict(code=code, basis=basis, objective=meta["objective"], basis_seed=meta["seed"],
                          routing=route, routing_seed=seed, p=p, p_mem=0, circuit_hash=h, **metrics)
            records.append(record)
            for policy in (("lut",) if lut_only else ("lut", "postselect")):
                ler = metrics["lut_ler_high"] if lut_only else metrics[f"{policy}_ler"]
                previous = best.get(policy)
                # Preserve the first circuit in a numerical tie.
                if previous is None or (ler < previous[0] and not math.isclose(ler, previous[0], rel_tol=1e-12)):
                    best[policy] = ler, circuit, record
    with (output / "routes.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)
    for policy, (ler, circuit, r) in best.items():
        circuit.to_file(output / f"best-{policy}.stim")
        if lut_only:
            print(f"{code} {meta['objective']} lowest LUT upper bound: {r['routing']} seed {r['routing_seed']}, "
                  f"conditional LER [{r['lut_ler_low']:.10g}, {ler:.10g}]")
        else:
            print(f"{code} {meta['objective']} {policy}: {r['routing']} seed {r['routing_seed']}, "
                  f"conditional LER {ler:.10g}, acceptance {r[policy+'_acceptance']:.4%}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path, nargs="+", help="Generated basis.json snapshots")
    parser.add_argument("--restarts", type=int, default=0, help="Additional routing seeds on each fixed basis")
    parser.add_argument("--p", type=float, default=.001, help="Physical operation fault probability")
    parser.add_argument("--lut-only", action="store_true",
                        help="Rank distance-three or distance-five routes by bounds on the finite-p LUT LER.")
    parser.add_argument("--projection-bits", type=int, default=14,
                        help="Flag parity bits for the LUT-only remainder bound (1 to 20, default 14).")
    parser.add_argument("--output", type=Path, default=Path("out/route-ranking"))
    args = parser.parse_args(argv)
    if not 0 < args.p < 1 or args.restarts < 0:
        parser.error("Use 0 < p < 1 and a nonnegative restart count.")
    if not 1 <= args.projection_bits <= 20 or (args.projection_bits != 14 and not args.lut_only):
        parser.error("Use --lut-only with 1 to 20 projection bits.")
    for path in args.snapshots:
        meta = json.loads(path.read_text())
        destination = args.output / meta["code"] / meta["basis"] / path.parent.name / f"p-{args.p}-restarts-{args.restarts}"
        if args.lut_only:
            destination = destination.with_name(destination.name + "-lut-only")
            if args.projection_bits != 14:
                destination = destination.with_name(destination.name + f"-bits-{args.projection_bits}")
        rank_basis(path, destination, args.p, args.restarts, lut_only=args.lut_only, projection_bits=args.projection_bits)


if __name__ == "__main__":
    main()
