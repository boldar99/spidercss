"""Compare prepared CSS circuits under operation noise with noiseless idle qubits."""
import argparse
import hashlib
import json
import os
import random
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import stim

from spidercss.benchmark import CP_SAT_SEED_MODULUS, default_estimate_ler, run_simulation
from spidercss.results_parser import wilson_score_interval
from spidercss.stim_utils import TWO_QUBIT_GATES
from spidercss.utils import (
    BENCHMARK_ROUTING_HEURISTICS, get_conj_M, list_SpiderCSS_routing_variants,
    load_FAO_circ, load_prep_checks, load_SpiderCSS_circ,
)


def _save_snapshot(path, contents):
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        tmp.write(contents)
    os.replace(tmp.name, path)


def _generated(code, checks, objective, routes, tries, seed, directory):
    from spidercss.cat_at_origin import cat_at_origin
    from spidercss.hook_errors import characterize_stabilizer_splits
    from spidercss.optimize_parity_matrix import row_optimize_matrix

    basis, row_check, col_check, row_logical, col_logical, d = checks
    directory.mkdir(parents=True, exist_ok=True)
    basis_path = directory / "basis.json"
    if basis_path.exists():
        row_matrix = np.array(json.loads(basis_path.read_text())["matrix"], dtype=np.int8)
    else:
        options = {}
        if objective == "logicals":
            options = dict(H_dual=col_check, L_row=row_logical, L_col=col_logical)
        cost, row_matrix = row_optimize_matrix(
            row_check, (d - 1) // 2, tries, rng=np.random.RandomState(seed), **options
        )
        record = dict(code=code, basis=basis, objective=objective, score=float(cost),
                      tries=tries, seed=seed, matrix=row_matrix.tolist())
        _save_snapshot(basis_path, json.dumps(record, indent=2) + "\n")

    hooks = None
    for route in routes:
        path = directory / f"{route}.stim"
        if not path.exists():
            if hooks is None:
                hooks = characterize_stabilizer_splits(get_conj_M(row_matrix))
            # Make each candidate independent of which routes were requested or cached.
            random.seed(seed)
            np.random.seed(seed)
            circ = cat_at_origin(
                row_matrix, d, basis=basis, analyze_hook_errors=True, _hook_results=hooks,
                is_perfect_code=code in ("7_1_3", "23_1_7"), routing_heuristic=route,
            )
            _save_snapshot(path, str(circ) + "\n")
        yield f"{directory.name}_{route}", stim.Circuit.from_file(path)


def _validate_candidate(circuit, basis, row_check):
    n = row_check.shape[1]
    if circuit.num_qubits < n:
        raise ValueError(f"The preparation circuit must contain {n} data qubits starting at 0.")
    measured = 0
    declared_flags = set()
    for op in circuit.flattened():
        if op.name in ("TICK", "QUBIT_COORDS"):
            continue
        targets = op.targets_copy()
        if op.name == "DETECTOR":
            if len(targets) != 1 or not targets[0].is_measurement_record_target:
                raise ValueError("This benchmark postselects individual flag bits, not parity detectors.")
            declared_flags.add(measured + targets[0].value)
            continue
        gate = stim.gate_data(op.name)
        supported = (op.name in {"R", "RX", "M", "MX", "MR"} or op.name in TWO_QUBIT_GATES
                     or (gate.is_single_qubit_gate and gate.is_unitary))
        if (not supported or op.gate_args_copy()
                or not all(t.is_qubit_target and not t.is_inverted_result_target for t in targets)):
            raise ValueError(f"Unsupported instruction in noiseless preparation circuit: {op}")
        if gate.produces_measurements:
            measured += len(targets)
    if declared_flags and declared_flags != set(range(measured)):
        raise ValueError("If detectors are supplied, each preparation measurement must be an individual flag.")
    # The Monte Carlo readout checks one basis. Check the complementary
    # stabilizers too, so a product state with the right readout cannot pass.
    sim = stim.TableauSimulator()
    sim.do(circuit)
    pauli = "X" if basis == "Z" else "Z"
    for row in row_check:
        observable = stim.PauliString(circuit.num_qubits)
        for q in np.flatnonzero(row):
            observable[int(q)] = pauli
        if sim.peek_observable_expectation(observable) != 1:
            raise ValueError("Noiseless state fails a complementary stabilizer. Check the code and basis.")


def _results_directory(output, code, basis, p, estimate_ler):
    return Path(output) / code / basis / f"p-{float(p)}" / ("ler" if estimate_ler else "flags")


def benchmark_candidate(code, circuit, name="candidate", *, p=0.001, samples=100_000,
                        output="out/stochastic", basis=None, workers=1, estimate_ler=None):
    """Benchmark a bare Stim state prep (all prep measurements are individual flags)."""
    if not name or Path(name).name != name:
        raise ValueError("Use a candidate name without directory separators.")
    basis, row_check, col_check, _, col_logical, d = load_prep_checks(code, basis)
    _validate_candidate(circuit, basis, row_check)
    if estimate_ler is None:
        estimate_ler = default_estimate_ler(code)
    # Preserve the paper's deterministic minimum-weight LUT and even-distance cut-off.
    max_weight = None if d % 2 else (d - 1) // 2
    results = _results_directory(output, code, basis, p, estimate_ler)
    return run_simulation(
        code, name, circuit, circuit, row_check, col_check, col_logical, max_weight,
        p, samples, estimate_ler, None, None, None, None,
        results_dir=results, basis=basis, p_mem=0, workers=workers, batch_size=25_000,
    )


def _print_comparison(stats):
    print("\nCandidate | circuit hash | CX | shots | accepted | acceptance | failures | conditional LER [95% Wilson interval]")
    for s in stats:
        accepted = s["num_samples"] - s["total_flagged"] - s["total_discarded"]
        ler = s["logical_error_rate"]
        rate = "n/a"
        if ler is not None:
            lo, hi = wilson_score_interval(ler, accepted)
            rate = f"{ler:.3g} [{max(0, lo):.3g}, {min(1, hi):.3g}]"
        failures = s["total_incorrect"] if s["estimate_ler"] else "n/a"
        print(f"{s['method']} | {s['circuit_hash']} | {s['num_cx']} | {s['num_samples']} | "
              f"{accepted} | {s['acceptance_rate']:.2%} | {failures} | {rate}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codes", nargs="+", required=True)
    parser.add_argument("--variants", nargs="+", choices=("cnot", "logicals", "deposited", "fao"),
                        help="Default: generate cnot and logicals, or just use the supplied --circuit files.")
    seeded_routes = [f"joint_resource_{h}" for h in BENCHMARK_ROUTING_HEURISTICS if h != "joint_resource"]
    parser.add_argument("--heuristics", nargs="+", choices=[*BENCHMARK_ROUTING_HEURISTICS, *seeded_routes],
                        help="Defaults to all five paper routing heuristics.")
    parser.add_argument("--circuit", type=Path, nargs="+", default=[], help="Bare .stim preparations for one code.")
    parser.add_argument("--basis", choices=("X", "Z"), help="Default: the code's paper preparation basis.")
    parser.add_argument("--tries", type=int, default=1_000, help="Row bases sampled per generated objective.")
    parser.add_argument("--seed", type=int, help="Synthesis seed (default: stable per-code seed).")
    parser.add_argument("--p", type=float, default=0.001)
    parser.add_argument("--samples", type=int, default=100_000, help="Cumulative shots per circuit.")
    parser.add_argument("--workers", type=int, default=1, help="Simulation processes.")
    decode = parser.add_mutually_exclusive_group()
    decode.add_argument("--flags-only", dest="decode", action="store_false", help="Only measure flag acceptance.")
    decode.add_argument("--estimate-ler", dest="decode", action="store_true", help="Build the LUT even for hard codes.")
    parser.set_defaults(decode=None)
    parser.add_argument("--report", action="store_true", help="Show all saved results for this code, basis, p and decoding mode.")
    parser.add_argument("--output", type=Path, default=Path("out/stochastic"))
    args = parser.parse_args(argv)
    if args.circuit and len(args.codes) != 1:
        parser.error("--circuit requires exactly one code")
    if min(args.tries, args.samples, args.workers) < 1 or not 0 <= args.p <= 1:
        parser.error("tries, samples and workers must be positive and p must be in [0, 1]")
    if args.seed is not None and not 0 <= args.seed < 2**32:
        parser.error("--seed must be an unsigned 32-bit integer")
    variants = args.variants or ([] if args.circuit else ["cnot", "logicals"])
    for code in args.codes:
        checks = load_prep_checks(code, args.basis)
        estimate_ler = default_estimate_ler(code) if args.decode is None else args.decode
        results = _results_directory(args.output, code, checks[0], args.p, estimate_ler)
        if args.report:
            paths = sorted(results.glob("*.json"))
            if not paths:
                parser.error(f"No saved results in {results}")
            print(results)
            _print_comparison([json.loads(path.read_text()) for path in paths])
            continue
        routes = args.heuristics or BENCHMARK_ROUTING_HEURISTICS
        seed = args.seed
        if seed is None:
            seed = int(hashlib.sha256(code.encode()).hexdigest()[:8], 16) % CP_SAT_SEED_MODULUS
        circuits_dir = args.output / code / checks[0] / "circuits"
        candidates = []
        for variant in variants:
            if variant == "fao":
                candidates.append(("FaO", load_FAO_circ(code, "scheduled")))
            elif variant == "deposited":
                available = list_SpiderCSS_routing_variants(code)
                deposited_routes = args.heuristics or available
                if not deposited_routes or set(deposited_routes) - set(available):
                    parser.error(f"Requested deposited routes unavailable for {code}. Available: {available}")
                print(f"Deposited {code} routes: {', '.join(deposited_routes)}")
                for route in deposited_routes:
                    candidates.append((f"deposited_{route}", load_SpiderCSS_circ(code, route)))
            else:
                directory = circuits_dir / f"{variant}-{args.tries}-{seed}"
                candidates.extend(_generated(code, checks, variant, routes, args.tries, seed, directory))
        candidates.extend((f"custom_{path.stem}", stim.Circuit.from_file(path)) for path in args.circuit)
        stats = [
            benchmark_candidate(code, circ, name, p=args.p, samples=args.samples, output=args.output,
                                workers=args.workers, basis=checks[0], estimate_ler=estimate_ler)
            for name, circ in candidates
        ]
        print(f"\n{code} ({checks[0]} basis), p={args.p}, idle noise=0")
        _print_comparison(stats)


if __name__ == "__main__":
    main()
