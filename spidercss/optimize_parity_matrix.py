from collections import Counter, defaultdict
from functools import lru_cache
import math
from pprint import pprint
import random
import warnings

import galois
import numpy as np

from spidercss.utils import find_pivots_in_matrix, load_qecc


def density_lower_bound(t):
    with warnings.catch_warnings(action="ignore"):
        return np.where(t == 1, np.inf,
                        (np.ceil((t + 3) / 2) * np.floor((t + 3) / 2)) /
                        (np.ceil((t + 3) / 2) * np.floor((t + 3) / 2) +
                         np.ceil((t - 3) / 2) * np.floor((t + 3) / 2) +
                         np.floor((t - 3) / 2) * np.ceil((t + 3) / 2))
                        )


def minimum_E_and_V(n, t):
    density = density_lower_bound(t)
    E_nec = np.ceil(n / density).astype(int)
    remainder = E_nec % 3
    adjustment = (3 - remainder) % 3
    E_final = E_nec + adjustment
    V_final = (2 * E_final) // 3
    return E_final, V_final


@lru_cache
def minimum_number_of_flags(n, t):
    if t == 0:
        return 0
    t_alt = np.floor(n / 2) - 1
    t = np.where(t < t_alt, t, t_alt)
    E, N = minimum_E_and_V(n, t)
    return (np.ceil(E - N + 2).astype(int) - 1).tolist()


def minimum_number_of_cnots(n, t):
    return n - 1 + 2 * minimum_number_of_flags(n, t)


def cnot_cost(M: np.ndarray, t: int) -> int:
    row_sums = np.sum(M, axis=1)
    column_sums = np.sum(M, axis=0)
    cost = 0
    for n in column_sums:
        if n > 1:
            cost += 2 * minimum_number_of_flags(n + 1, t)
    for n in row_sums:
        cost += n - 1 + 2 * minimum_number_of_flags(n, t)
    return cost


def ancilla_cost(M: np.ndarray, t: int) -> int:
    row_sums = np.sum(M, axis=1)
    column_sums = np.sum(M, axis=0)
    cost = 0
    for n in column_sums:
        if n > 1:
            cost += minimum_number_of_flags(n + 1, t)
    for n in row_sums:
        cost += minimum_number_of_flags(n, t)
    return cost


def precompute_failing_subsets(
    H_check: np.ndarray,
    L_check: np.ndarray,
    t: int,
) -> tuple[np.ndarray, np.ndarray, dict[tuple[int, ...], float]]:
    """Precomputes all weight-(t+1) data-qubit error subsets that cause a logical error.

    Under perfect syndrome extraction (using ``H_check``) and minimum-weight
    decoding (correcting all errors of weight <= t), a weight-(t+1) error ``S``:
      * fails with probability ``1.0`` if a weight <= t error shares its syndrome
        but lies in a different logical coset;
      * fails with probability ``1 - c_l / C`` (``0.5`` for symmetric 2-way ties)
        if its syndrome's minimum weight is ``t + 1`` and multiple logical cosets tie;
      * fails with probability ``0.0`` otherwise.

    Args:
        H_check: Parity-check matrix detecting this error type (shape ``(r, n)``).
        L_check: Logical operator matrix anticommuting with logical errors of
            this type (shape ``(k, n)`` or ``(n,)``).
        t: Maximum guaranteed correctable weight, ``(d - 1) // 2``.

    Returns:
        ``(fail_subsets, fail_probs, fail_dict)`` where ``fail_subsets`` has shape
        ``(m, t + 1)``, ``fail_probs`` has shape ``(m,)``, and ``fail_dict`` maps
        each sorted failing tuple to its failure probability.
    """
    H = np.atleast_2d(np.asarray(H_check, dtype=np.int8)) & 1
    L = np.atleast_2d(np.asarray(L_check, dtype=np.int8)) & 1
    n = H.shape[1]
    w = t + 1

    if L.shape[1] != n:
        raise ValueError(f"Column count mismatch: H_check has {n}, L_check has {L.shape[1]}.")
    if not 0 <= t < n:
        raise ValueError("Expected a correctable weight 0 <= t < n.")

    # Represent each qubit's syndrome and logical action as arbitrary-precision bitmasks.
    syn_col = [0] * n
    log_col = [0] * n
    for q in range(n):
        s_mask = 0
        for row_idx in np.flatnonzero(H[:, q]):
            s_mask |= 1 << int(row_idx)
        syn_col[q] = s_mask

        l_mask = 0
        for row_idx in np.flatnonzero(L[:, q]):
            l_mask |= 1 << int(row_idx)
        log_col[q] = l_mask

    # Pass 1: syndromes achievable with weight <= t map uniquely to their logical coset.
    low_weight_syn: dict[int, int] = {0: 0}

    def _fill_low_weight(start: int, remaining: int, cur_syn: int, cur_log: int) -> None:
        if remaining == 0:
            if low_weight_syn.setdefault(cur_syn, cur_log) != cur_log:
                raise ValueError("Ambiguous logical cosets at weight <= t. Use t = (d - 1) // 2.")
            return
        limit = n - remaining + 1
        for q in range(start, limit):
            _fill_low_weight(q + 1, remaining - 1, cur_syn ^ syn_col[q], cur_log ^ log_col[q])

    for weight in range(1, t + 1):
        _fill_low_weight(0, weight, 0, 0)

    # Pass 2: classify all weight-(t+1) subsets.
    fail_list: list[tuple[tuple[int, ...], float]] = []
    tied_by_syn: dict[int, list[tuple[tuple[int, ...], int]]] = defaultdict(list)
    buf = [0] * w

    def _scan_weight_w(start: int, depth: int, cur_syn: int, cur_log: int) -> None:
        remaining = w - depth
        if remaining == 1:
            for q in range(start, n):
                s = cur_syn ^ syn_col[q]
                l = cur_log ^ log_col[q]
                buf[depth] = q
                if s in low_weight_syn:
                    if l != low_weight_syn[s]:
                        fail_list.append((tuple(buf), 1.0))
                else:
                    tied_by_syn[s].append((tuple(buf), l))
            return

        limit = n - remaining + 1
        for q in range(start, limit):
            buf[depth] = q
            _scan_weight_w(q + 1, depth + 1, cur_syn ^ syn_col[q], cur_log ^ log_col[q])

    _scan_weight_w(0, 0, 0, 0)

    # Pass 3: resolve ties among weight-(t+1) minimum-weight syndromes.
    for entries in tied_by_syn.values():
        counts = Counter(l for _, l in entries)
        if len(counts) > 1:
            total = len(entries)
            for combo, l in entries:
                p_fail = 1.0 - counts[l] / total
                if p_fail > 0.0:
                    fail_list.append((combo, p_fail))

    if not fail_list:
        return np.empty((0, w), dtype=np.intp), np.empty((0,), dtype=np.float64), {}

    fail_subsets = np.array([c for c, _ in fail_list], dtype=np.intp)
    fail_probs = np.array([p for _, p in fail_list], dtype=np.float64)
    fail_dict = dict(fail_list)
    return fail_subsets, fail_probs, fail_dict


class LogicalFaultCounter:
    """Counts leading-order weight-(t+1) Pauli fault configurations on bipartite internal edges
    that cause a logical error (X, Z, or both) after perfect syndrome extraction and decoding.
    Each component independently chooses a uniformly random minimum-weight correction.
    This score excludes faults elsewhere in the extracted circuit and flag postselection.

    For an up-to-permutation RREF matrix ``M`` (shape ``(r, n)``) with pivot columns ``P``
    (row spiders) and non-pivot columns ``J`` (column spiders), each internal edge ``(i, j)``
    (where ``M[i, j] == 1`` and ``j in J``) propagates:
      * one Pauli type to the column-spider boundary ``j in J`` (checked by ``H_col_check, L_col_check``),
      * the opposite Pauli type to the row-spider boundary ``p_i in P`` (checked by ``H_row_check, L_row_check``),
      * a Y fault to both boundaries simultaneously.
    """

    def __init__(
        self,
        H_row_check: np.ndarray,
        L_row_check: np.ndarray,
        H_col_check: np.ndarray,
        L_col_check: np.ndarray,
        t: int,
    ) -> None:
        self.t = int(t)
        self.w = self.t + 1

        H_row = np.atleast_2d(np.asarray(H_row_check, dtype=np.int8)) & 1
        L_row = np.atleast_2d(np.asarray(L_row_check, dtype=np.int8)) & 1
        H_col = np.atleast_2d(np.asarray(H_col_check, dtype=np.int8)) & 1
        L_col = np.atleast_2d(np.asarray(L_col_check, dtype=np.int8)) & 1
        self.n = H_row.shape[1]
        if H_col.shape[1] != self.n:
            raise ValueError("Row and column checks must address the same data qubits.")

        self.fail_subsets_row, self.fail_probs_row, self.fail_dict_row = precompute_failing_subsets(
            H_row, L_row, self.t
        )
        self.two_pow_w = float(1 << self.w)
        self.fail_mask_row = {
            sum(1 << q for q in combo): p for combo, p in self.fail_dict_row.items()
        }
        if np.array_equal(H_row, H_col) and np.array_equal(L_row, L_col):
            self.fail_subsets_col = self.fail_subsets_row
            self.fail_probs_col = self.fail_probs_row
            self.fail_dict_col = self.fail_dict_row
            self.fail_mask_col = self.fail_mask_row
        else:
            self.fail_subsets_col, self.fail_probs_col, self.fail_dict_col = precompute_failing_subsets(
                H_col, L_col, self.t
            )
            self.fail_mask_col = {
                sum(1 << q for q in combo): p for combo, p in self.fail_dict_col.items()
            }

    def _extract_weights(self, M: np.ndarray) -> tuple[dict[int, int], np.ndarray, np.ndarray]:
        if M.ndim != 2 or M.shape[1] != self.n:
            raise ValueError(f"Expected a row basis on {self.n} data qubits.")
        M = np.asarray(M)
        pivots, rows_without_pivots = find_pivots_in_matrix(M)
        if rows_without_pivots:
            raise ValueError("M does not have the unique-ones property (not up-to-permutation RREF).")

        n = M.shape[1]
        col_sums = np.sum(M, axis=0)
        row_sums = np.sum(M, axis=1)

        w_row = np.zeros(n, dtype=np.int64)
        w_col = col_sums.astype(np.int64, copy=True)
        for row_idx, pivot_col in pivots.items():
            w_row[pivot_col] = int(row_sums[row_idx]) - 1
            w_col[pivot_col] = 0

        return pivots, w_row, w_col

    def _marginal_counts(
        self, w_row: np.ndarray, w_col: np.ndarray
    ) -> tuple[float, float]:
        if len(self.fail_probs_row):
            n_row = self.two_pow_w * float(
                np.dot(self.fail_probs_row, np.prod(w_row[self.fail_subsets_row], axis=1))
            )
        else:
            n_row = 0.0

        if len(self.fail_probs_col):
            n_col = self.two_pow_w * float(
                np.dot(self.fail_probs_col, np.prod(w_col[self.fail_subsets_col], axis=1))
            )
        else:
            n_col = 0.0

        return n_row, n_col

    def lower_bound(
        self, M: np.ndarray
    ) -> tuple[float, float, float, dict[int, int], np.ndarray, np.ndarray]:
        """Fast vectorized lower bound on the exact logical fault count."""
        pivots, w_row, w_col = self._extract_weights(M)
        n_row, n_col = self._marginal_counts(w_row, w_col)
        lb = n_row + n_col - min(n_row, n_col) / self.two_pow_w
        return lb, n_row, n_col, pivots, w_row, w_col

    def _count_y_both(
        self,
        M: np.ndarray,
        pivots: dict[int, int],
        w_row: np.ndarray,
        w_col: np.ndarray,
        n_row: float,
        n_col: float,
    ) -> float:
        """Exact inclusion-exclusion correction for all-Y weight-(t+1) matchings
        that simultaneously trigger both a row-boundary and a column-boundary logical error.
        """
        if n_row == 0.0 or n_col == 0.0:
            return 0.0

        col_prods = np.prod(w_col[self.fail_subsets_col], axis=1)
        row_prods = np.prod(w_row[self.fail_subsets_row], axis=1)
        col_active = np.flatnonzero(col_prods > 0)
        row_active = np.flatnonzero(row_prods > 0)
        if len(col_active) == 0 or len(row_active) == 0:
            return 0.0

        col_work = int(np.sum(col_prods[col_active]))
        row_work = int(np.sum(row_prods[row_active]))

        w = self.w
        pivot_set = set(pivots.values())

        if col_work <= row_work:
            # Map each non-pivot column j -> tuple of incident pivot bitmasks (1 << p_i).
            nbr_bits: dict[int, tuple[int, ...]] = {}
            for j in range(M.shape[1]):
                if j not in pivot_set:
                    nbr_bits[j] = tuple(1 << pivots[int(r)] for r in np.flatnonzero(M[:, j]))
            active_subsets = self.fail_subsets_col[col_active]
            active_probs = self.fail_probs_col[col_active]
            other_mask_dict = self.fail_mask_row
        else:
            # Map each pivot qubit p_i -> tuple of incident non-pivot bitmasks (1 << j).
            nbr_bits = {}
            for r, p_col in pivots.items():
                nbr_bits[p_col] = tuple(
                    1 << int(j) for j in np.flatnonzero(M[r]) if int(j) != p_col
                )
            active_subsets = self.fail_subsets_row[row_active]
            active_probs = self.fail_probs_row[row_active]
            other_mask_dict = self.fail_mask_col

        total_y_both = 0.0
        last_depth = w - 1
        get_other = other_mask_dict.get

        for idx in range(len(active_subsets)):
            subset = active_subsets[idx]
            p_this = float(active_probs[idx])
            nbr_lists = [nbr_bits[int(q)] for q in subset]

            def _dfs(depth: int, used_mask: int) -> float:
                acc = 0.0
                if depth == last_depth:
                    for nb_bit in nbr_lists[last_depth]:
                        if not (used_mask & nb_bit):
                            p_other = get_other(used_mask | nb_bit)
                            if p_other is not None:
                                acc += p_other
                    return acc
                for nb_bit in nbr_lists[depth]:
                    if not (used_mask & nb_bit):
                        acc += _dfs(depth + 1, used_mask | nb_bit)
                return acc

            total_y_both += p_this * _dfs(0, 0)

        return total_y_both

    def count_breakdown(self, M: np.ndarray) -> tuple[float, float, float, float]:
        """Returns ``(total_logicals, row_logicals, col_logicals, y_both_overlap)``."""
        _, n_row, n_col, pivots, w_row, w_col = self.lower_bound(M)
        n_y_both = self._count_y_both(M, pivots, w_row, w_col, n_row, n_col)
        return n_row + n_col - n_y_both, n_row, n_col, n_y_both

    def count(self, M: np.ndarray) -> float:
        """Returns the exact expected number of weight-(t+1) internal-edge Pauli fault
        configurations resulting in a logical error (X, Z, or both).
        """
        return self.count_breakdown(M)[0]


def logical_cost(
    M: np.ndarray,
    H_dual: np.ndarray,
    L_row: np.ndarray,
    L_col: np.ndarray,
    t: int,
    *,
    logical_counter: LogicalFaultCounter | None = None,
) -> float:
    """Computes the leading-order weight-(t+1) logical fault count on internal edges of ``M``.

    Args:
        M: Up-to-permutation RREF parity-check matrix (e.g. ``H_x`` for Z-basis prep).
        H_dual: Dual parity-check matrix (e.g. ``H_z`` when ``M = H_x``).
        L_row: Logical operators checking row-spider boundary faults (e.g. ``L_x`` when ``M = H_x``).
        L_col: Logical operators checking column-spider boundary faults (e.g. ``L_z`` when ``M = H_x``).
        t: Maximum guaranteed correctable weight, ``(d - 1) // 2``.
        logical_counter: Optional precomputed :class:`LogicalFaultCounter` to reuse across calls.
    """
    if logical_counter is not None and logical_counter.t != t:
        raise ValueError("The precomputed logical counter must use the requested t.")
    counter = logical_counter or LogicalFaultCounter(M, L_row, H_dual, L_col, t)
    return counter.count(M)


# --- OPTIMIZATION FUNCTIONS ---
def has_unique_ones_property(M: np.ndarray) -> bool:
    """Checks if each row has a '1' that is the unique '1' in its column."""
    col_sums = np.sum(M, axis=0)
    cols_with_one = np.where(col_sums == 1)[0]
    if len(cols_with_one) < M.shape[0]: return False
    found_rows = np.unique(np.argmax(M[:, cols_with_one], axis=0))
    return len(found_rows) == M.shape[0]


def row_optimize_matrix(
    M: np.ndarray,
    t: int,
    max_basis_tries: int = 1_000,
    rng=None,
    *,
    H_dual: np.ndarray | None = None,
    L_row: np.ndarray | None = None,
    L_col: np.ndarray | None = None,
    logical_counter: LogicalFaultCounter | None = None,
) -> tuple[float, np.ndarray]:
    """Finds a low-cost row basis.

    By default, minimizes :func:`cnot_cost`. When ``logical_counter`` or
    ``(H_dual, L_row, L_col)`` are provided, minimizes the leading-order
    weight-(t+1) logical fault count (counting both row- and column-boundary
    logicals, with ties weighted by minimum-weight correction multiplicity),
    using :func:`cnot_cost` as a tie-breaker.

    Pass a NumPy-compatible random generator to make the search independent
    of ambient global random state.  The default retains the historical
    ``np.random`` behaviour for existing callers.
    """
    use_logical = logical_counter is not None or (
        H_dual is not None or L_row is not None or L_col is not None
    )
    if use_logical:
        if logical_counter is None:
            if H_dual is None or L_row is None or L_col is None:
                raise ValueError(
                    "Must provide all of H_dual, L_row, and L_col (or logical_counter) "
                    "to optimize for logical fault count."
                )
            logical_counter = LogicalFaultCounter(M, L_row, H_dual, L_col, t)
        return row_optimize_matrix_for_logicals(
            M,
            H_dual=H_dual,
            L_row=L_row,
            L_col=L_col,
            t=t,
            max_basis_tries=max_basis_tries,
            rng=rng,
            logical_counter=logical_counter,
        )

    r, c = M.shape
    
    GF2 = galois.GF(2)
    A = GF2(M).row_reduce()
    k = np.sum(np.any(A, axis=1))

    # --- PHASE 1: Row Operations (Find best basis) ---
    best_row_op_M = None
    best_row_op_cost = float('inf')
    if has_unique_ones_property(M):
        best_row_op_M = M
        best_row_op_cost = cnot_cost(M, t)

    cols_arr = np.arange(c)

    for _ in range(max_basis_tries):
        (np.random if rng is None else rng).shuffle(cols_arr)
        
        A_perm = GF2(M[:, cols_arr]).row_reduce()
        A_k_perm = np.array(A_perm[:k])
        
        inv_cols = np.empty_like(cols_arr)
        inv_cols[cols_arr] = np.arange(c)
        M_new = A_k_perm[:, inv_cols]

        cost = cnot_cost(M_new, t)
        if cost < best_row_op_cost:
            best_row_op_cost = cost
            best_row_op_M = M_new.copy()

    if best_row_op_M is None:
        raise ValueError("Could not find any valid matrix representation.")

    matrix_after_row_ops = best_row_op_M.copy()
    return best_row_op_cost, matrix_after_row_ops


def row_optimize_matrix_for_logicals(
    M: np.ndarray,
    H_dual: np.ndarray | None,
    L_row: np.ndarray | None,
    L_col: np.ndarray | None,
    t: int,
    max_basis_tries: int = 1_000,
    rng=None,
    *,
    logical_counter: LogicalFaultCounter | None = None,
) -> tuple[float, np.ndarray]:
    """Finds an up-to-permutation RREF row basis of ``M`` minimizing the leading-order
    weight-(t+1) logical fault count (with :func:`cnot_cost` as a tie-breaker).
    """
    if logical_counter is None:
        if H_dual is None or L_row is None or L_col is None:
            raise ValueError("Must provide H_dual, L_row, and L_col when logical_counter is None.")
        logical_counter = LogicalFaultCounter(M, L_row, H_dual, L_col, t)
    elif logical_counter.t != t:
        raise ValueError("The precomputed logical counter must use the requested t.")

    _, c = M.shape
    GF2 = galois.GF(2)
    A = GF2(M).row_reduce()
    k = int(np.sum(np.any(A, axis=1)))

    best_M: np.ndarray | None = None
    best_logical_cost = float("inf")
    best_cnot = float("inf")
    eps = 1e-12

    if has_unique_ones_property(M):
        best_M = M.copy()
        best_logical_cost = logical_counter.count(M)
        best_cnot = cnot_cost(M, t)

    cols_arr = np.arange(c)
    rand = np.random if rng is None else rng

    for _ in range(max_basis_tries):
        rand.shuffle(cols_arr)

        A_perm = GF2(M[:, cols_arr]).row_reduce()
        A_k_perm = np.array(A_perm[:k])

        inv_cols = np.empty_like(cols_arr)
        inv_cols[cols_arr] = np.arange(c)
        M_new = A_k_perm[:, inv_cols]

        lb, n_row, n_col, pivots, w_row, w_col = logical_counter.lower_bound(M_new)
        if lb > best_logical_cost + eps:
            continue

        n_y_both = logical_counter._count_y_both(M_new, pivots, w_row, w_col, n_row, n_col)
        cost = n_row + n_col - n_y_both

        if cost < best_logical_cost - eps:
            best_logical_cost = cost
            best_cnot = cnot_cost(M_new, t)
            best_M = M_new.copy()
        elif abs(cost - best_logical_cost) <= eps:
            cur_cnot = cnot_cost(M_new, t)
            if cur_cnot < best_cnot:
                best_logical_cost = cost
                best_cnot = cur_cnot
                best_M = M_new.copy()

    if best_M is None:
        raise ValueError("Could not find any valid matrix representation.")

    return best_logical_cost, best_M


# Example Execution
if __name__ == "__main__":
    is_self_dual, H_z, H_x, L_x, L_z, d = load_qecc("49_1_7")
    t = d // 2

    # We want H_reduce_X to reduce X faults, so it must be X-type stabilizers.
    # We want H_reduce_Z to reduce Z faults, so it must be Z-type stabilizers.
    H_reduce_X = H_x
    H_reduce_Z = H_z

    _, row_M = row_optimize_matrix(H_x, t=t, max_basis_tries=10_000)
    # row_M = pivot_optimize_parity_matrix(H_x, t=t, max_basis_tries=100_000)


    print(f"Original matrix:")
    print(f"Original CNOT cost (t={t}): {cnot_cost(H_x, t)}")
    print("np.array([")
    for row in H_x:
        print("  [", end="")
        for r in row[:-1]:
            print(f"{r}, ", end="")
        print(f"{row[-1]}],")
    print("])")
    print()

    print(f"After Row Operations:")
    print(f"CNOT cost (t={t}): {cnot_cost(row_M, t)}")
    print("np.array([")
    for row in row_M:
        print("  [", end="")
        for r in row[:-1]:
            print(f"{r}, ", end="")
        print(f"{row[-1]}],")
    print("])")

    # print(f"After Row & Column Operations:")
    # print(f"Column Operations Applied (target, source): {col_ops}")
    # print(f"CNOT cost (t={t}): {cnot_cost(final_M, t)}")
    # print("np.array([")
    # for row in final_M:
    #     print("  [", end="")
    #     for r in row[:-1]:
    #         print(f"{r}, ", end="")
    #     print(f"{row[-1]}],")
    # print("])")
