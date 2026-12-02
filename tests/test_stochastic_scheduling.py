import json
import random

import galois
import numpy as np
import pytest
import stim

from spidercss.benchmark import make_benchmark_readout
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import conditional_lut_bounds, passes_lut_fault_check
from spidercss.optimize_parity_matrix import (
    has_unique_ones_property,
    row_optimize_matrix,
)
from spidercss.rank_routes import score_readout
from spidercss.stim_utils import explode_circuit
from spidercss.stochastic_benchmark import main as benchmark
from spidercss.stochastic_scheduling import (
    RETIMINGS,
    cnot_orders,
    main,
    optimize_stochastic_schedule,
    pivot_bases,
    retime,
)
from spidercss.utils import load_prep_checks, load_SpiderCSS_circ


def test_pivot_bases_are_distinct_invertible_changes():
    matrix = np.array(
        [[1, 0, 0, 1, 1], [0, 1, 0, 1, 0], [0, 0, 1, 1, 1]], dtype=np.uint8
    )
    original = matrix.copy()
    options = pivot_bases(matrix, 3, 10)
    assert len(options) > 1
    assert len({m.tobytes() for m in [matrix, *options]}) == len(options) + 1
    for other in options:
        assert has_unique_ones_property(other)
        np.testing.assert_array_equal(
            galois.GF(2)(matrix).row_space(), galois.GF(2)(other).row_space()
        )
    np.testing.assert_array_equal(matrix, original)
    np.testing.assert_array_equal(options[0], pivot_bases(matrix, 3, 1)[0])


def test_probability_bounds_cover_physical_channel_with_and_without_pruning():
    checks = np.array([[1, 1, 0], [0, 1, 1]])
    logicals = np.array([[1, 0, 0]])
    decoder = LutDecoder(checks)
    readout = stim.Circuit("""
        R 0 1 2 3 4
        DEPOLARIZE1(0.02) 0 0
        CX 0 3 0 4
        X_ERROR(0.03) 3 4
        DEPOLARIZE2(0.02) 1 2
        M 3 4 0 1 2
        DETECTOR rec[-3] rec[-2]
        DETECTOR rec[-2] rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-3]
    """)
    exact = score_readout(readout, checks, logicals, decoder)
    for cutoff, cap in [(1e-25, 100), (1e-25, 1), (0.04, 100)]:
        bounds = conditional_lut_bounds(
            readout, checks, logicals, decoder, branch_cutoff=cutoff, max_states=cap
        )
        for name in ("lut_acceptance", "lut_ler"):
            assert (
                bounds[name + "_low"] - 1e-14
                <= exact[name]
                <= bounds[name + "_high"] + 1e-14
            )
        assert (bounds["omitted_mass_bound"] > 0) == (cutoff == 0.04 or cap == 1)
        if cap == 1:
            unprojected = conditional_lut_bounds(
                readout,
                checks,
                logicals,
                decoder,
                branch_cutoff=cutoff,
                max_states=cap,
                projection_bits=0,
            )
            assert bounds["omitted_mass_bound"] < unprojected["omitted_mass_bound"]


@pytest.mark.parametrize("n", [3, 5])
def test_fault_guard_matches_distinct_physical_locations(n):
    checks = np.eye(n, dtype=np.uint8)[:-1] ^ np.eye(n, dtype=np.uint8)[1:]
    logicals = np.eye(n, dtype=np.uint8)[:1]
    decoder = LutDecoder(checks)
    circ = stim.Circuit()
    circ.append("R", range(n + 1))
    circ.append("DEPOLARIZE1", range(n + 1), 0.001)
    circ.append("TICK")
    circ.append("DEPOLARIZE1", range(n + 1), 0.00001)
    circ.append("M", [n, *range(n)])
    for i in range(n - 1):
        circ.append("DETECTOR", [stim.target_rec(i - n), stim.target_rec(i - n + 1)])
    circ.append("OBSERVABLE_INCLUDE", [stim.target_rec(-n)], 0)
    exact = score_readout(circ, checks, logicals, decoder)
    for k in (1, 2, 3):
        safe = all(exact[f"lut_faults_{j}"] == 0 for j in range(1, k + 1))
        assert safe == (k <= (n - 1) // 2)
        assert passes_lut_fault_check(circ, checks, logicals, decoder, k) == safe


def test_legal_order_changes_preserve_measurements_and_ideal_cnot_action():
    circ = stim.Circuit(
        "R 0 1 2 3\nH 0 2\nCX 0 1 2 3\nM 1 3\nDETECTOR rec[-1]\nTICK\nH 0"
    )

    def wire_ops(c):
        return [
            [
                str(op)
                for op in explode_circuit(c)
                if any(t.is_qubit_target and t.value == q for t in op.targets_copy())
            ]
            for q in range(4)
        ]

    for policy in RETIMINGS:
        alternative = retime(circ, 2, policy)
        assert wire_ops(alternative) == wire_ops(circ)
        assert [op for op in explode_circuit(alternative) if op.name == "M"] == [
            op for op in explode_circuit(circ) if op.name == "M"
        ]
        assert str(alternative).endswith("DETECTOR rec[-1]\nTICK\nH 0")
    unitary = stim.Circuit("CX 0 1 2 3 0 4 4 1\nTICK\nCX 1 0")
    alternatives = list(cnot_orders(unitary))
    assert alternatives
    assert all(
        c.to_tableau() == unitary.to_tableau() and str(c).endswith("TICK\nCX 1 0")
        for c in alternatives
    )


def test_seeded_optimizer_retains_incumbent_on_a_tie_and_replays(tmp_path):
    basis, rows, h, _, logicals, _ = load_prep_checks("7_1_3")
    _, matrix = row_optimize_matrix(rows, 1, 4, rng=np.random.RandomState(12))
    old = load_SpiderCSS_circ("7_1_3")
    state = random.getstate()
    for seed in (13, 14):
        result = optimize_stochastic_schedule(
            "7_1_3",
            [matrix.astype(bool)],
            incumbents=[old],
            seed=seed,
            p=0,
            rounds=1,
            neighbors=4,
            pivots=1,
        )
        assert result.circuit == old and result.ler_high == 0
    assert random.getstate() == state
    with pytest.raises(ValueError, match="row basis|Row basis"):
        optimize_stochastic_schedule("7_1_3", [matrix[:1]])
    options = {
        "seed": 13,
        "pivots": 1,
        "rounds": 1,
        "neighbors": 4,
        "p_mem": 0.00001,
        "incumbents": [old],
    }
    result = optimize_stochastic_schedule("7_1_3", [matrix], **options)
    assert result.evaluations >= 5
    top = conditional_lut_bounds(
        make_benchmark_readout(old, basis, h, logicals, 0.001, 0.00001),
        h,
        logicals,
        LutDecoder(h),
    )
    assert result.circuit == old or result.ler_high < top["lut_ler_low"]
    record = tmp_path / "basis.json"
    record.write_text(
        json.dumps(
            {"code": "7_1_3", "basis": basis, "matrix": matrix.tolist(), "seed": 13}
        )
    )
    old.to_file(tmp_path / "old.stim")
    output = tmp_path / "nested" / "winner.stim"
    main(
        [
            str(record),
            "--incumbent",
            str(tmp_path / "old.stim"),
            "--rounds",
            "1",
            "--neighbors",
            "4",
            "--pivots",
            "1",
            "--p-mem",
            "0.00001",
            "--output",
            str(output),
        ]
    )
    assert stim.Circuit.from_file(output) == result.circuit


def test_benchmark_separates_noise_specific_schedules_and_shots(tmp_path):
    args = [
        "--codes",
        "7_1_3",
        "--variants",
        "logicals",
        "--heuristics",
        "stochastic",
        "--tries",
        "2",
        "--samples",
        "10",
        "--workers",
        "1",
        "--output",
        str(tmp_path),
    ]
    for mem in ("0", ".00001"):
        benchmark([*args, "--p-mem", mem])
    assert len(list(tmp_path.rglob("stochastic-*.stim"))) == 2
    records = [json.loads(f.read_text()) for f in tmp_path.rglob("*_lut-full.json")]
    assert {r["p_mem"] for r in records} == {0, 0.00001}
    assert len(records) == 2 and all(r["num_samples"] == 10 for r in records)
