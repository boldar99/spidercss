import csv
import fcntl
import hashlib
import json
import multiprocessing as mp
import os
import random
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

os.environ["KMP_WARNINGS"] = "0"

import numpy as np
import stim
from tqdm import tqdm

from spidercss.lut_decoder import LutDecoder
from spidercss.resource_targets import ReuseTarget
from spidercss.stim_utils import make_stim_circ_noisy, get_cnot_depth
from spidercss.utils import (
    get_project_root,
    BENCHMARK_ROUTING_HEURISTICS,
    load_prep_checks,
    load_qecc_data,
    prep_basis,
    load_FAO_circ,
    load_SpiderCSS_circ,
    list_SpiderCSS_routing_variants,
    FAO_simp_QECCS,
    FAO_hard_QECCS,
    very_hard_QECCS,
)
BENCHMARK_REUSE_TARGETS = (ReuseTarget.QUBITS, ReuseTarget.DEPTH, ReuseTarget.BALANCED, ReuseTarget.NONE)
CP_SAT_SEED_MODULUS = 2**31 - 1

_G_DECODER = None
_G_H_X = None
_worker_batch = None


def _simulate_batch(batch_size, *, sampler, h_transpose, l_transpose, decoder):
    samples = sampler.sample(batch_size)
    n = h_transpose.shape[0]
    is_flagged = np.any(samples[:, :-n], axis=1)
    num_flagged = np.sum(is_flagged)

    if decoder is None:
        return batch_size, int(num_flagged), 0, None

    filtered_samples = samples[~is_flagged]
    raw_measurements = filtered_samples[:, -n:]

    syndromes = (raw_measurements.astype(np.uint8) @ h_transpose) & 1

    corrections, valid_mask = decoder.batch_decode_z(syndromes)

    valid_corrections = corrections[valid_mask]
    num_discarded = len(syndromes) - len(valid_corrections)

    valid_measurements = raw_measurements[valid_mask]
    corrected_measurements = valid_measurements ^ valid_corrections

    predicted_logicals = (corrected_measurements.astype(np.uint8) @ l_transpose) & 1

    incorrect_predictions = np.any(predicted_logicals, axis=1)
    num_incorrect = np.sum(incorrect_predictions)

    return batch_size, int(num_flagged), int(num_discarded), int(num_incorrect)


def _append_flag_detectors(circuit, n_data):
    # The original circuit already declares the final syndrome checks. Each
    # earlier measurement is an individual flag, including on reused ancillas.
    for i in range(circuit.num_measurements - n_data):
        circuit.append("DETECTOR", [stim.target_rec(i - circuit.num_measurements)])


def _check_ideal_readout(circuit, H, L):
    """Prove all flag bits, syndrome bits and logical readouts are identically zero."""
    ideal = circuit.without_noise()
    n = H.shape[1]
    _append_flag_detectors(ideal, n)
    try:
        ideal.detector_error_model()
    except ValueError as exc:
        raise ValueError("Noiseless flags, syndromes or logicals are nondeterministic. "
                         "Check the preparation circuit, code and basis.") from exc
    ref = ideal.reference_sample().astype(np.uint8)
    if ref[:-n].any() or ((np.vstack((H, L)) @ ref[-n:]) & 1).any():
        raise ValueError("Noiseless preparation has a nonzero flag, syndrome or logical.")


def _postselect_batch(batch_size, *, sampler, flag_mask):
    detections, logicals = sampler.sample(batch_size, bit_packed=True, separate_observables=True)
    accepted = ~detections.any(axis=1)
    flagged = int(np.count_nonzero((detections & flag_mask).any(axis=1)))
    discarded = batch_size - flagged - int(np.count_nonzero(accepted))
    incorrect = int(np.count_nonzero(accepted & logicals.any(axis=1)))
    return batch_size, flagged, discarded, incorrect


def _make_batch_sampler(circ_str, h, l, decoder, postselect=False):
    circuit = stim.Circuit(circ_str)
    if postselect:
        first_flag = circuit.num_detectors
        _append_flag_detectors(circuit, h.shape[1])
        flag_mask = np.packbits(np.arange(circuit.num_detectors) >= first_flag, bitorder="little")
        return partial(_postselect_batch, sampler=circuit.compile_detector_sampler(), flag_mask=flag_mask)
    return partial(_simulate_batch, sampler=circuit.compile_sampler(),
                   h_transpose=h.T.astype(np.uint8), l_transpose=l.T.astype(np.uint8), decoder=decoder)


def _init_worker(*args):
    global _worker_batch
    # Each child creates an independent Stim sampler after forking.
    _worker_batch = _make_batch_sampler(*args)


def _sample_in_worker(size):
    return _worker_batch(size)


def _batch_results(batches, workers, circ_str, h, l, decoder, postselect=False):
    args = (circ_str, h, l, decoder, postselect)
    if workers == 1 or len(batches) == 1:
        yield from map(_make_batch_sampler(*args), batches)
        return
    with ProcessPoolExecutor(max_workers=min(workers, len(batches)), mp_context=mp.get_context("fork"),
                             initializer=_init_worker, initargs=args) as pool:
        futures = [pool.submit(_sample_in_worker, size) for size in batches]
        for future in as_completed(futures):
            yield future.result()


def default_estimate_ler(code):
    return code not in {*FAO_hard_QECCS(), *very_hard_QECCS()}


def _paper_decoding_policy(code, basis, estimate_ler, max_weight):
    try:
        d = load_qecc_data(code)["d"]
    except FileNotFoundError:
        return False
    cutoff = None if d % 2 else (d - 1) // 2
    return basis == prep_basis(code) and estimate_ler == default_estimate_ler(code) and max_weight == cutoff


def make_benchmark_readout(scheduled_circ, basis, checks, logicals, p, p_mem):
    """Build the benchmark's noisy preparation and ideal final readout."""
    n_data = checks.shape[1]
    noisy_circ, _ = make_stim_circ_noisy(scheduled_circ, p, one_cnot_per_layer=True, p_mem=p_mem)
    noisy_circ.append("M" + basis, range(n_data))
    for row in checks:
        noisy_circ.append("DETECTOR", [stim.target_rec(q - n_data) for q in np.flatnonzero(row)])
    for idx, row in enumerate(logicals):
        noisy_circ.append("OBSERVABLE_INCLUDE", [stim.target_rec(q - n_data) for q in np.flatnonzero(row)], idx)
    _check_ideal_readout(noisy_circ, checks, logicals)
    return noisy_circ


def run_simulation(code, method_name, circ_with_reuse, scheduled_circ, H_x, H_z, L_z, max_weight,
                   p, num_samples, estimate_ler, num_qubits_max, depth_max, num_qubits_min, depth_min,
                   *, p_mem=None, results_dir=None, basis=None, workers=None, batch_size=1_000_000,
                   postselect=False):
    global _G_DECODER, _G_H_X
    if workers is None:
        workers = max(1, mp.cpu_count() - 2)
    if num_samples < 1 or batch_size < 1 or workers < 1:
        raise ValueError("Samples, batch size and workers must be positive.")
    if postselect and not estimate_ler:
        raise ValueError("Syndrome postselection requires estimating logical errors.")
    n_data = H_x.shape[1]
    basis = prep_basis(code) if basis is None else basis
    noisy_circ = make_benchmark_readout(scheduled_circ, basis, H_z, L_z, p, p_mem)

    num_cx = 0
    for operation in circ_with_reuse.flattened():
        if operation.name not in {"CX", "CNOT"}:
            continue
        targets = operation.targets_copy()
        num_cx += sum(
            all(target.is_qubit_target for target in targets[index:index + 2])
            for index in range(0, len(targets), 2)
        )
    num_flags = circ_with_reuse.num_qubits - H_z.shape[1]
    num_qubits_original = circ_with_reuse.num_qubits

    circ_str = str(noisy_circ)
    circ_hash = hashlib.sha256(circ_str.encode()).hexdigest()[:16]

    # The deposited files use the circuit hash alone. New experiments also key
    # by decoding policy, which can change the interpretation of identical shots.
    cache_key = circ_hash
    if (results_dir is None and p_mem is None and not postselect
            and _paper_decoding_policy(code, basis, estimate_ler, max_weight)):
        results_dir = get_project_root() / "simulation_results"
    else:
        results_dir = Path(results_dir or "out/benchmark")
        policy = f"lut-{max_weight if max_weight is not None else 'full'}" if estimate_ler else "flags"
        if postselect:
            policy = "postselect"
        cache_key += f"_{policy}"
    results_dir.mkdir(parents=True, exist_ok=True)

    _G_H_X = H_z
    csv_file = results_dir / f"{code}_{cache_key}.csv"
    with csv_file.open("a+", newline="") as cache:
        fcntl.flock(cache, fcntl.LOCK_EX)
        cache.seek(0)
        total_shots = total_flagged = total_discarded = 0
        total_incorrect = 0 if estimate_ler else None
        for row in csv.DictReader(cache):
            total_shots += int(row["total_shots"])
            total_flagged += int(row["num_flagged"])
            total_discarded += int(row["num_discarded"])
            if estimate_ler:
                total_incorrect += int(row["num_incorrect"])
        remaining = max(0, num_samples - total_shots)
        if remaining:
            use_lut = estimate_ler and not postselect
            decoder = _G_DECODER if use_lut else None
            cutoff = n_data if max_weight is None else max_weight
            if use_lut and (decoder is None or not np.array_equal(decoder.H, H_z)
                            or decoder.max_weight != cutoff):
                decoder = LutDecoder(H_z.copy(), max_decodable_weight=max_weight)
                _G_DECODER = decoder
            batches = [min(batch_size, remaining - i) for i in range(0, remaining, batch_size)]
            writer = csv.writer(cache)
            if cache.tell() == 0:
                writer.writerow(["total_shots", "num_flagged", "num_discarded", "num_incorrect"])
            with tqdm(total=remaining, desc=f"{code} [{method_name}]") as progress:
                for shots, flagged, discarded, incorrect in _batch_results(
                    batches, workers, circ_str, H_z, L_z, decoder, postselect
                ):
                    writer.writerow([shots, flagged, discarded, incorrect])
                    cache.flush()
                    total_shots += shots
                    total_flagged += flagged
                    total_discarded += discarded
                    if estimate_ler:
                        total_incorrect += incorrect
                    progress.update(shots)
        else:
            print(f"[{code} - {method_name}] Using {total_shots} cached samples from {csv_file}")

        AR = 1.0 - (total_flagged / total_shots) if total_shots > 0 else 0.0
        total_valid_corrections = total_shots - total_flagged - total_discarded
        total_AR = total_valid_corrections / total_shots if total_shots > 0 else None

        if estimate_ler:
            LER = total_incorrect / total_valid_corrections if total_valid_corrections > 0 else None
        else:
            LER = None

        stats = {
            "code": code,
            "method": method_name,
            "p": p,
            "p_mem": p / 100 if p_mem is None else p_mem,
            "basis": basis,
            "estimate_ler": estimate_ler,
            "decoding_policy": "postselect" if postselect else ("lut" if estimate_ler else "flags"),
            "max_decodable_weight": None if postselect else max_weight,
            "num_samples": total_shots,
            "total_flagged": total_flagged,
            "total_discarded": total_discarded,
            "total_incorrect": total_incorrect,
            "logical_error_rate": LER,
            "acceptance_rate": total_AR,
            "raw_acceptance_rate": AR,
            "num_cx": num_cx,
            "cnot_depth": get_cnot_depth(circ_with_reuse),
            "num_flags": num_flags,
            "num_qubits_original": num_qubits_original,
            "num_qubits_max": num_qubits_max,
            "depth_max": depth_max,
            "num_qubits_min": num_qubits_min,
            "depth_min": depth_min,
            "circuit_hash": circ_hash,
            "perfect_stim": str(circ_with_reuse),
            "noisy_circuit": circ_str,
        }

        print(f"--- Results for {method_name} ---")
        if stats['logical_error_rate'] is not None:
            print(f"Logical Error Rate = {stats['logical_error_rate']:.4e}", end=";\t ")
        if stats['acceptance_rate'] is not None:
            print(f"Acceptance Rate = {stats['acceptance_rate']:.4f}", end=";\t ")
        print(f"CXs = {stats['num_cx']}")
        print()

        json_file = results_dir / f"{code}_{method_name}_{cache_key}.json"
        with NamedTemporaryFile(mode="w", dir=results_dir, delete=False) as f:
            json.dump(stats, f, indent=4)
        os.replace(f.name, json_file)

    return stats


def benchmark_state_prep(
    code: str,
    p: float,
    num_samples_fn,
    estimate_ler: bool,
    heuristic: str = "exact",
    routing_heuristics=None,
):
    global _G_DECODER
    seed_val = (int(hashlib.sha256(code.encode()).hexdigest()[:8], 16) % CP_SAT_SEED_MODULUS)
    random.seed(seed_val)
    np.random.seed(seed_val)

    _, H_x, H_z, _, L_z, d = load_prep_checks(code)
    max_weight = None if bool(d % 2) else (d - 1) // 2
    num_samples = num_samples_fn(d)

    _G_DECODER = None

    all_stats = []

    # ==========================
    # FAO Processing
    # ==========================
    print(f"[{code}] Loading FAO circuits...")
    try:
        # 1. Max Reuse (loaded from assets/circuits/FAO/{code}_qubits.stim)
        fao_max = load_FAO_circ(code, "qubits")
        num_qubits_max_fao = fao_max.num_qubits
        depth_max_fao = get_cnot_depth(fao_max)
        print(f"[{code} FaO] Max Reuse -> Qubits: {num_qubits_max_fao}, Depth: {depth_max_fao}")

        # 2. Min Reuse (loaded from assets/circuits/FAO/{code}_depth.stim)
        fao_min = load_FAO_circ(code, "depth")
        num_qubits_min_fao = fao_min.num_qubits
        depth_min_fao = get_cnot_depth(fao_min)
        print(f"[{code} FaO] Min Reuse -> Qubits: {num_qubits_min_fao}, Depth: {depth_min_fao}")

        # 3. No Reuse (Scheduled) - loaded from assets/circuits/FAO/{code}_scheduled.stim
        fao_scheduled = load_FAO_circ(code, "scheduled")

        stats_fao = run_simulation(
            code,
            "FaO",
            fao_scheduled,
            fao_scheduled,
            H_x,
            H_z,
            L_z,
            max_weight,
            p,
            num_samples,
            estimate_ler,
            num_qubits_max_fao,
            depth_max_fao,
            num_qubits_min_fao,
            depth_min_fao,
        )
        all_stats.append(stats_fao)
    except FileNotFoundError:
        print(f"[{code}] No FAO circuit found, skipping FaO benchmark...")

    # ==========================
    # SpiderCSS Processing
    # ==========================
    print(f"[{code}] Loading SpiderCSS Max/Min Reuse circuits...")

    # 1. Max Reuse (loaded from assets/circuits/SpiderCSS/{code}_qubits.stim)
    cao_max = load_SpiderCSS_circ(code, "qubits")
    num_qubits_max_cao = cao_max.num_qubits
    depth_max_cao = get_cnot_depth(cao_max)
    print(f"[{code} SpiderCSS] Max Reuse -> Qubits: {num_qubits_max_cao}, Depth: {depth_max_cao}")

    # 2. Min Reuse (loaded from assets/circuits/SpiderCSS/{code}_depth.stim)
    cao_min = load_SpiderCSS_circ(code, "depth")
    num_qubits_min_cao = cao_min.num_qubits
    depth_min_cao = get_cnot_depth(cao_min)
    print(f"[{code} SpiderCSS] Min Reuse -> Qubits: {num_qubits_min_cao}, Depth: {depth_min_cao}")

    # 3. No Reuse (Scheduled) - loaded from assets/circuits/SpiderCSS/{code}_{routing_heuristic}.stim
    available_heuristics = list_SpiderCSS_routing_variants(code)
    if routing_heuristics == "all":
        heuristics_to_run = available_heuristics
    elif routing_heuristics is not None:
        heuristics_to_run = [h for h in routing_heuristics if h in available_heuristics]
    else:
        heuristics_to_run = [h for h in BENCHMARK_ROUTING_HEURISTICS if h in available_heuristics] or available_heuristics

    for routing_heuristic in heuristics_to_run:
        print(f"[{code}] Loading SpiderCSS LER simulation circuit for {routing_heuristic}...")
        cao_scheduled = load_SpiderCSS_circ(code, routing_heuristic)
        stats_cao = run_simulation(
            code,
            f"SpiderCSS ({routing_heuristic})",
            cao_scheduled,
            cao_scheduled,
            H_x,
            H_z,
            L_z,
            max_weight,
            p,
            num_samples,
            estimate_ler,
            num_qubits_max_cao,
            depth_max_cao,
            num_qubits_min_cao,
            depth_min_cao,
        )
        all_stats.append(stats_cao)

    return all_stats


def benchmark(code_iterator, p, num_samples, estimate_ler=True, heuristic="exact", routing_heuristics=None):
    for code in code_iterator:
        print(f"--- Benchmarking {code} ---")
        benchmark_state_prep(
            code,
            p,
            num_samples_fn=num_samples,
            estimate_ler=estimate_ler,
            heuristic=heuristic,
            routing_heuristics=routing_heuristics,
        )


def benchmark_triorthogonal_codes(routing_heuristics=None):
    return benchmark(["49_1_5", "95_1_7"], 0.001, num_samples=lambda d: 250_000_000, estimate_ler=True, routing_heuristics=routing_heuristics)


def benchmark_simple_codes(routing_heuristics=None):
    return benchmark(FAO_simp_QECCS(), 0.001, num_samples=lambda d: 200_000_000 if d < 5 else 1_000_000_000, estimate_ler=True, routing_heuristics=routing_heuristics)


def benchmark_hard_codes(routing_heuristics=None):
    return benchmark(FAO_hard_QECCS(), 0.001, num_samples=lambda d: 10_000_000, estimate_ler=False, routing_heuristics=routing_heuristics)


def benchmark_very_hard_codes(routing_heuristics=None):
    return benchmark(very_hard_QECCS(), 0.0001, num_samples=lambda d: 1_000_000, estimate_ler=False, heuristic="greedy", routing_heuristics=routing_heuristics)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Benchmark deposited FAO and SpiderCSS state preparation circuits.")
    parser.add_argument("--codes", nargs="+", default=None, help="Specific QECC code names to benchmark.")
    parser.add_argument("--heuristics", nargs="+", default=None, help="Specific SpiderCSS routing heuristics to benchmark.")
    parser.add_argument("--all-heuristics", action="store_true", help="Benchmark all deposited SpiderCSS routing heuristics for each code.")
    parser.add_argument("--p", type=float, default=None, help="Physical error rate override.")
    parser.add_argument("--samples", type=int, default=None, help="Number of Monte Carlo samples override.")
    args = parser.parse_args()

    rh = "all" if args.all_heuristics else args.heuristics
    if args.codes:
        hard_set = set(FAO_hard_QECCS())
        very_hard_set = set(very_hard_QECCS())
        for code in args.codes:
            if code in very_hard_set:
                p_val = args.p if args.p is not None else 0.0001
                samples_fn = (lambda d, s=args.samples: s) if args.samples is not None else (lambda d: 1_000_000)
                benchmark([code], p_val, num_samples=samples_fn, estimate_ler=False, heuristic="greedy", routing_heuristics=rh)
            elif code in hard_set:
                p_val = args.p if args.p is not None else 0.001
                samples_fn = (lambda d, s=args.samples: s) if args.samples is not None else (lambda d: 10_000_000)
                benchmark([code], p_val, num_samples=samples_fn, estimate_ler=False, routing_heuristics=rh)
            else:
                p_val = args.p if args.p is not None else 0.001
                samples_fn = (lambda d, s=args.samples: s) if args.samples is not None else (lambda d: 250_000_000 if d < 5 else 500_000_000)
                benchmark([code], p_val, num_samples=samples_fn, estimate_ler=True, routing_heuristics=rh)
    else:
        # benchmark_triorthogonal_codes(routing_heuristics=rh)
        benchmark_simple_codes(routing_heuristics=rh)
        # benchmark_hard_codes(routing_heuristics=rh)
        # benchmark_very_hard_codes(routing_heuristics=rh)
