from collections import Counter, defaultdict
import itertools

import galois
import numpy as np
import pytest

from spidercss.optimize_parity_matrix import (
    LogicalFaultCounter,
    cnot_cost,
    has_unique_ones_property,
    logical_cost,
    precompute_failing_subsets,
    row_optimize_matrix,
    row_optimize_matrix_for_logicals,
)
from spidercss.utils import find_pivots_in_matrix, load_qecc


def _brute_force_decode_table(H_check: np.ndarray, L_check: np.ndarray, max_w: int):
    """Builds exact minimum-weight syndrome -> failure probability map for errors of weight <= max_w."""
    H = np.atleast_2d(np.asarray(H_check, dtype=np.int8)) & 1
    L = np.atleast_2d(np.asarray(L_check, dtype=np.int8)) & 1
    n = H.shape[1]

    min_w_for_syn: dict[tuple[int, ...], int] = {}
    logs_for_syn: dict[tuple[int, ...], list[tuple[int, ...]]] = defaultdict(list)

    for w in range(max_w + 1):
        for combo in itertools.combinations(range(n), w):
            e = np.zeros(n, dtype=np.int8)
            for q in combo:
                e[q] = 1
            syn = tuple(int(x) for x in ((H @ e) % 2))
            log = tuple(int(x) for x in ((L @ e) % 2))
            if syn not in min_w_for_syn:
                min_w_for_syn[syn] = w
                logs_for_syn[syn].append(log)
            elif min_w_for_syn[syn] == w:
                logs_for_syn[syn].append(log)

    def fail_prob(e: np.ndarray) -> float:
        syn = tuple(int(x) for x in ((H @ e) % 2))
        log = tuple(int(x) for x in ((L @ e) % 2))
        logs = logs_for_syn[syn]
        counts = Counter(logs)
        return 1.0 - counts[log] / len(logs)

    return fail_prob


def _brute_force_internal_edge_logicals(
    M: np.ndarray,
    H_row_check: np.ndarray,
    L_row_check: np.ndarray,
    H_col_check: np.ndarray,
    L_col_check: np.ndarray,
    t: int,
) -> tuple[float, float, float, float]:
    """Enumerates EVERY weight-(t+1) Pauli fault configuration on all internal edges of M."""
    pivots, rows_without_pivots = find_pivots_in_matrix(M)
    assert not rows_without_pivots
    pivot_set = set(pivots.values())
    n = M.shape[1]
    w = t + 1

    # Internal edges: (pivot_qubit_of_row_i, non_pivot_col_j)
    edges = []
    for i in range(M.shape[0]):
        p_i = pivots[i]
        for j in range(n):
            if j not in pivot_set and M[i, j] == 1:
                edges.append((p_i, j))

    fail_row = _brute_force_decode_table(H_row_check, L_row_check, w)
    fail_col = _brute_force_decode_table(H_col_check, L_col_check, w)

    total = 0.0
    total_row = 0.0
    total_col = 0.0
    total_both = 0.0

    for edge_subset in itertools.combinations(edges, w):
        for paulis in itertools.product(("X", "Z", "Y"), repeat=w):
            e_row = np.zeros(n, dtype=np.int8)
            e_col = np.zeros(n, dtype=np.int8)
            for (p_i, j), pauli in zip(edge_subset, paulis):
                if pauli in ("X", "Y"):
                    e_col[j] ^= 1
                if pauli in ("Z", "Y"):
                    e_row[p_i] ^= 1

            p_r = fail_row(e_row)
            p_c = fail_col(e_col)
            total_row += p_r
            total_col += p_c
            total_both += p_r * p_c
            total += p_r + p_c - p_r * p_c

    return total, total_row, total_col, total_both


def _random_rref_basis(M: np.ndarray, rng: np.random.RandomState) -> np.ndarray:
    GF2 = galois.GF(2)
    c = M.shape[1]
    k = int(np.sum(np.any(GF2(M).row_reduce(), axis=1)))
    perm = np.arange(c)
    rng.shuffle(perm)
    A_k = np.array(GF2(M[:, perm]).row_reduce()[:k], dtype=np.int8)
    inv = np.empty_like(perm)
    inv[perm] = np.arange(c)
    return A_k[:, inv]


@pytest.mark.parametrize("code", ["7_1_3", "9_1_3"])
def test_logical_fault_counter_matches_brute_force(code: str):
    _, H_x, H_z, L_x, L_z, d = load_qecc(code)
    t = (d - 1) // 2
    counter = LogicalFaultCounter(H_x, L_x, H_z, L_z, t)

    rng = np.random.RandomState(123)
    for _ in range(5):
        M = _random_rref_basis(H_x, rng)
        got = counter.count_breakdown(M)
        expected = _brute_force_internal_edge_logicals(M, H_x, L_x, H_z, L_z, t)
        assert got == pytest.approx(expected, abs=1e-9)


def test_tie_weighting_on_even_distance_codes():
    """Verifies exact tie-breaking failure probabilities:
    - [[20, 2, 6]] (d=6, t=2, k=2): no weight-3 error is beaten by weight <= 2,
      and symmetric 4-way logical coset ties have failure probability 0.75.
    - 4-qubit repetition code (d=4, t=1, k=1): every weight-2 error ties 2-way
      with its complement, giving exact failure probability 0.5.
    """
    _, _, H_z_20, _, L_z_20, d_20 = load_qecc("20_2_6")
    assert d_20 == 6
    t_20 = (d_20 - 1) // 2
    fail_subsets_20, fail_probs_20, _ = precompute_failing_subsets(H_z_20, L_z_20, t_20)
    assert len(fail_subsets_20) > 0
    assert np.all(fail_probs_20 < 1.0)
    assert np.allclose(fail_probs_20, 0.75)

    H_rep4 = np.array([[1, 1, 0, 0], [0, 1, 1, 0], [0, 0, 1, 1]], dtype=np.int8)
    L_rep4 = np.array([[1, 0, 0, 0]], dtype=np.int8)
    fail_subsets_4, fail_probs_4, _ = precompute_failing_subsets(H_rep4, L_rep4, t=1)
    assert len(fail_subsets_4) == 6
    assert np.allclose(fail_probs_4, 0.5)


@pytest.mark.parametrize("code", ["7_1_3", "9_1_3", "17_1_5", "20_2_6", "23_1_7", "49_1_5"])
def test_lower_bound_is_sound_and_optimizer_improves_or_matches(code: str):
    _, H_x, H_z, L_x, L_z, d = load_qecc(code)
    t = (d - 1) // 2
    counter = LogicalFaultCounter(H_x, L_x, H_z, L_z, t)

    rng = np.random.RandomState(7)
    for _ in range(10):
        M = _random_rref_basis(H_x, rng)
        lb, n_row, n_col, _, _, _ = counter.lower_bound(M)
        exact, e_row, e_col, n_y_both = counter.count_breakdown(M)
        assert n_row == pytest.approx(e_row)
        assert n_col == pytest.approx(e_col)
        assert lb <= exact + 1e-9
        assert exact <= n_row + n_col + 1e-9
        assert n_y_both >= -1e-12

    opt_cost, opt_M = row_optimize_matrix(
        H_x,
        t,
        max_basis_tries=200,
        rng=np.random.RandomState(42),
        H_dual=H_z,
        L_row=L_x,
        L_col=L_z,
    )
    assert has_unique_ones_property(opt_M)
    assert opt_cost == pytest.approx(counter.count(opt_M))

    # Row space of opt_M must equal row space of H_x
    GF2 = galois.GF(2)
    rref_orig = np.array(GF2(H_x).row_reduce())
    rref_opt = np.array(GF2(opt_M).row_reduce())
    rref_orig = rref_orig[np.any(rref_orig, axis=1)]
    rref_opt = rref_opt[np.any(rref_opt, axis=1)]
    assert np.array_equal(rref_orig, rref_opt)


def test_cnot_mode_backwards_compatibility_and_tie_breaking():
    _, H_x, H_z, L_x, L_z, d = load_qecc("7_1_3")
    t = (d - 1) // 2

    # Default CNOT mode still works unchanged
    c_cost, c_M = row_optimize_matrix(H_x, t, max_basis_tries=50, rng=np.random.RandomState(0))
    assert has_unique_ones_property(c_M)
    assert c_cost == cnot_cost(c_M, t)

    # Convenience functions agree with each other
    l_cost_1, l_M_1 = row_optimize_matrix_for_logicals(
        H_x, H_z, L_x, L_z, t, max_basis_tries=50, rng=np.random.RandomState(0)
    )
    l_cost_2, l_M_2 = row_optimize_matrix(
        H_x,
        t,
        max_basis_tries=50,
        rng=np.random.RandomState(0),
        H_dual=H_z,
        L_row=L_x,
        L_col=L_z,
    )
    assert l_cost_1 == pytest.approx(l_cost_2)
    assert np.array_equal(l_M_1, l_M_2)
    assert l_cost_1 == pytest.approx(logical_cost(l_M_1, H_z, L_x, L_z, t))


def test_even_distance_rejects_uncorrectable_radius():
    _, hx, hz, lx, lz, d = load_qecc("20_2_6")
    with pytest.raises(ValueError, match="Ambiguous logical cosets"):
        LogicalFaultCounter(hx, lx, hz, lz, d // 2)


def test_pruned_search_selects_brute_force_best_scored_basis():
    _, hx, hz, lx, lz, d = load_qecc("12_2_4")
    t = (d - 1) // 2
    tries = 15
    seed = 123
    rng = np.random.RandomState(seed)
    cols = np.arange(hx.shape[1])
    candidates = [hx] if has_unique_ones_property(hx) else []
    for _ in range(tries):
        rng.shuffle(cols)
        reduced = np.asarray(galois.GF(2)(hx[:, cols]).row_reduce())
        candidates.append(reduced[reduced.any(axis=1)][:, np.argsort(cols)])

    scores = [
        (_brute_force_internal_edge_logicals(m, hx, lx, hz, lz, t)[0], cnot_cost(m, t))
        for m in candidates
    ]
    best = min(scores)
    score, matrix = row_optimize_matrix_for_logicals(
        hx, hz, lx, lz, t, tries, rng=np.random.RandomState(seed)
    )
    assert (score, cnot_cost(matrix, t)) == pytest.approx(best)
