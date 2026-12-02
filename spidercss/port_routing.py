"""Order row-spider ports using the LUT response to a masked propagating fault."""
import numpy as np

from spidercss.benchmark import make_benchmark_readout
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import _lut_masks, lut_fault_counts
from spidercss.spider_leg_matcher import linearize, port_chains
from spidercss.utils import find_pivots_in_matrix

PORT_HEURISTICS = ('critical_path_first', 'earliest_start_first', 'active_spider_first')


class SuffixPortRule:
    """Prefer row suffixes that remain LUT-correctable after a flag readout flip.

    The structural proxy models one spreading fault, one masked flag, and
    (at distance five) one additional single-data-qubit flip. It treats each
    possible suffix equally. Only the final circuit check counts physical faults.
    """
    def __init__(self, matrix, checks, logicals, decoder, distance):
        if distance not in (3, 5):
            raise ValueError('Suffix-port routing supports distances three and five.')
        pivots, missing = find_pivots_in_matrix(matrix)
        if missing:
            raise ValueError('Each row spider needs a pivot.')
        columns = [q for q in range(matrix.shape[1]) if q not in pivots.values()]
        _, bad = _lut_masks(checks, logicals, decoder)
        data_signatures = (1 << np.arange(len(checks)+len(logicals))) @ np.vstack((checks, logicals))
        self.columns = data_signatures[columns]
        self.risk = bad.astype(np.int64)
        if distance == 5:
            states = np.arange(len(bad))
            self.risk = sum(bad[states ^ s].astype(np.int64) for s in data_signatures)

    def apply(self, edge_order):
        """Choose strict downhill adjacent row swaps, preserving every column's port order."""
        state = port_chains(edge_order)
        row_count = len({row for row, _ in edge_order})
        order = tuple(edge_order)
        moves = []
        while True:
            candidates = []
            for r, chain in enumerate(state[:row_count]):
                suffix = 0
                for j in range(len(chain)-1, 0, -1):
                    left, right = chain[j-1], chain[j]
                    # Only the suffix between these two ports changes.
                    old = suffix ^ self.columns[right[1]]
                    new = suffix ^ self.columns[left[1]]
                    gain = int(self.risk[old] - self.risk[new])
                    if gain > 0:
                        candidates.append((-gain, r, j))
                    suffix = old

            for negative_gain, r, j in sorted(candidates):
                chain = state[r]
                new_chain = (*chain[:j-1], chain[j], chain[j-1], *chain[j+1:])
                proposal = (*state[:r], new_chain, *state[r+1:])
                feasible = linearize(proposal)
                if feasible is not None:
                    moves.append((chain[j-1], chain[j], -negative_gain))
                    order, state = feasible, proposal
                    break
            else:
                return order, moves


def physical_score(circuit, basis, checks, logicals, decoder, distance):
    weight = (distance+1)//2
    readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
    counts = lut_fault_counts(readout, checks, logicals, decoder, max_faults=weight)
    if any(counts[f'lut_faults_{k}'] for k in range(1, weight)):
        return float('inf')
    return counts[f'lut_faults_{weight}']


def checked_suffix_route(compile_route, heuristic, matrix, basis, checks, logicals, distance):
    """Use the proposed order only when its full leading fault count improves."""
    decoder = LutDecoder(checks)
    rule = SuffixPortRule(matrix, checks, logicals, decoder, distance)
    original, start = compile_route(heuristic)
    order, moves = rule.apply(start)
    best = original
    best_score = physical_score(original, basis, checks, logicals, decoder, distance)
    if moves:
        proposed, _ = compile_route(edge_order=order)
        score = physical_score(proposed, basis, checks, logicals, decoder, distance)
        if score < best_score:
            best, best_score = proposed, score
    if not np.isfinite(best_score):
        raise ValueError('Both port orders admit logical LUT failures below t+1 faults.')
    return best
