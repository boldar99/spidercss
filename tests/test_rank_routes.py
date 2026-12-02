import csv
import json
from itertools import combinations, permutations
from math import prod

import numpy as np
import pytest
import stim

from experiments.distance_three_routes import canonical_orders
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import _accepted_up_to_four, _omitted_mass_bound, lut_fault_counts, lut_rate_bounds
from spidercss.rank_routes import main, score_readout
from spidercss.stochastic_benchmark import main as benchmark_main


def test_enumeration_covers_each_reachable_port_assignment_once():
    # A 2x2 cycle with a pendant edge exercises both shared and disjoint spiders.
    edges = [(0, 0), (1, 1), (0, 1), (1, 0), (1, 2)]
    def local_orders(order):
        return tuple(tuple(e for e in order if edges[e][side] == v)
                     for side in (0, 1) for v in sorted({e[side] for e in edges}))
    all_assignments = {local_orders(order) for order in permutations(range(len(edges)))}
    enumerated = [local_orders(order) for order in canonical_orders(edges)]
    assert len(enumerated) == len(all_assignments) and set(enumerated) == all_assignments


def test_distinct_fault_locations_and_decoder_policies():
    p = .02
    circ = stim.Circuit(f"""
        R 0 1 2 3
        X_ERROR({p}) 0 1 2 3
        M 3 0 1 2
        DETECTOR rec[-3] rec[-2]
        DETECTOR rec[-2] rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-3]
    """)
    checks = np.array([[1, 1, 0], [0, 1, 1]])
    scores = score_readout(circ, checks, np.array([[1, 0, 0]]), LutDecoder(checks))
    assert scores["lut_faults_1"] == 0 and scores["lut_faults_2"] == 3
    assert scores["postselect_faults_2"] == 0 and scores["postselect_faults_3"] == 1
    assert scores["lut_acceptance"] == pytest.approx(1-p)
    assert scores["lut_ler"] == pytest.approx(3*p*p - 2*p**3)
    passing_data = (1-p)**3 + p**3
    assert scores["postselect_acceptance"] == pytest.approx((1-p)*passing_data)
    assert scores["postselect_ler"] == pytest.approx(p**3/passing_data)


def test_two_qubit_depolarization_is_one_location():
    p = .01
    circ = stim.Circuit(f"""
        R 0 1
        DEPOLARIZE2({p}) 0 1
        M 0 1
        DETECTOR rec[-2] rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-2]
    """)
    checks = np.array([[1, 1]])
    scores = score_readout(circ, checks, np.array([[1, 0]]), LutDecoder(checks))
    assert scores["postselect_faults_1"] == pytest.approx(4/15)
    assert scores["postselect_faults_2"] == 0
    assert scores["postselect_ler"] == pytest.approx((4*p/15)/(1-8*p/15))


def test_sparse_lut_scoring_preserves_high_flags_and_excludes_repeated_locations():
    checks = np.array([[1, 1, 0], [0, 1, 1]])
    logicals = np.array([[1, 0, 0]])
    decoder = LutDecoder(checks)
    readout = stim.Circuit("""
        DEPOLARIZE2(0.03) 0 1 2 3
        X_ERROR(0.03) 0 1 3
        M 3 0 1 2
        DETECTOR rec[-3] rec[-2]
        DETECTOR rec[-2] rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-3]
    """)
    narrow = stim.Circuit("R 0 1 2 3") + readout
    dense = score_readout(narrow, checks, logicals, decoder)
    wide = stim.Circuit("R 0 1 2 3")
    wide.append("M", [3] * 67)  # The live flag and the observable now exceed 64 bits.
    wide += readout
    counts = lut_fault_counts(wide, checks, logicals, decoder)
    for k in (1, 2, 3):
        assert counts[f"lut_faults_{k}"] == pytest.approx(dense[f"lut_faults_{k}"])
    bounds = lut_rate_bounds(wide, checks, logicals, decoder, projection_bits=2)
    assert bounds["lut_ler_low"] - 1e-14 <= dense["lut_ler"] <= bounds["lut_ler_high"] + 1e-14


def test_bounded_lut_expansion_counts_zero_flag_combinations_exactly_once():
    events = [(a, i % 4, .01*(i+1)) for i, a in enumerate([1, 2, 1, 3, 4, 6, 7, 2])]
    exact = np.zeros(4)
    tail = 0.
    for k in range(len(events)+1):
        for subset in combinations(range(len(events)), k):
            flags = signature = 0
            for i in subset:
                f, x, _ = events[i]
                flags ^= f
                signature ^= x
            if flags:
                continue
            weight = prod(q if j in subset else 1-q for j, (_, _, q) in enumerate(events))
            if k <= 4:
                exact[signature] += weight
            else:
                tail += weight
    np.testing.assert_allclose(_accepted_up_to_four(events, 4), exact, rtol=1e-13)
    assert _omitted_mass_bound(events, 3, 3) == pytest.approx(tail)
    assert _omitted_mass_bound(events, 3, 1) >= tail


def test_score_saved_routes_and_freeze_basis_on_restart(tmp_path):
    benchmark_main(["--codes", "7_1_3", "--variants", "cnot", "--tries", "2",
                    "--samples", "1", "--output", str(tmp_path / "benchmark")])
    snapshot, = (tmp_path / "benchmark").rglob("basis.json")
    original = snapshot.read_bytes()
    main([str(snapshot), "--output", str(tmp_path / "ranks"), "--restarts", "1"])
    report, = (tmp_path / "ranks").rglob("routes.csv")
    with report.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 10
    assert snapshot.read_bytes() == original
    saved_hashes = {json.loads(p.read_text())["circuit_hash"] for p in (tmp_path / "benchmark").rglob("*_lut-full.json")}
    assert {r["circuit_hash"] for r in rows if r["routing_seed"] == r["basis_seed"]} == saved_hashes
    for policy in ("lut", "postselect"):
        assert stim.Circuit.from_file(report.parent / f"best-{policy}.stim").num_qubits > 7


def test_distance_five_lut_only_ranks_by_upper_bound(tmp_path):
    benchmark_main(["--codes", "17_1_5", "--variants", "cnot", "--tries", "2",
                    "--samples", "1", "--output", str(tmp_path / "benchmark")])
    snapshot, = (tmp_path / "benchmark").rglob("basis.json")
    main([str(snapshot), "--lut-only", "--projection-bits", "8", "--output", str(tmp_path / "ranks")])
    report, = (tmp_path / "ranks").rglob("routes.csv")
    with report.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 5
    assert all(0 < float(r["lut_ler_low"]) <= float(r["lut_ler_high"]) for r in rows)
    winner = min(rows, key=lambda r: float(r["lut_ler_high"]))
    assert (report.parent / "best-lut.stim").read_text() == (snapshot.parent / f"{winner['routing']}.stim").read_text()
    assert not (report.parent / "best-postselect.stim").exists()
