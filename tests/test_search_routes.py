import csv
import json
import random

import numpy as np
import pytest
import stim

from spidercss.benchmark import make_benchmark_readout
from spidercss.cat_at_origin import cat_at_origin
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import lut_fault_counts
from spidercss.search_routes import linearize, main, neighbors, port_chains, search
from spidercss.stochastic_benchmark import main as benchmark_main
from spidercss.utils import load_prep_checks


def test_swaps_preserve_other_ports_and_composite_group_order():
    order = ((0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (0, 2))
    groups = {e: int(e == (2, 0)) for e in order}
    start = port_chains(order)
    swaps = list(neighbors(start, groups, {start}, random.Random(3)))
    insertions = list(neighbors(start, groups, {start}, random.Random(3), insertions=True))
    assert set(s for s, _ in swaps) < set(s for s, _ in insertions)
    for state, route in insertions:
        assert port_chains(route) == state
        assert {e for e in route} == set(order)
        assert sum(a != b for a, b in zip(start, state)) == 1
        col0 = [groups[e] for e in route if e[1] == 0]
        assert col0 == sorted(col0)
    # A four-edge precedence cycle has no feasible extraction.
    a, b, c, d = (0, 0), (0, 1), (1, 1), (1, 0)
    assert linearize(((a, b), (c, d), (d, a), (b, c))) is None


@pytest.mark.parametrize('method', ['greedy', 'anneal', 'insertion-greedy', 'walk'])
def test_each_method_has_a_reproducible_distinct_proposal_budget(method):
    order = tuple((r, c) for r in range(3) for c in range(3))
    start = port_chains(order)
    groups = dict.fromkeys(order, 0)
    def run():
        seen = {start}
        def evaluate(state, proposal):
            assert state not in seen and port_chains(proposal) == state
            seen.add(state)
            return sum(chain[0][1] for chain in state)
        return search(start, 10, groups, evaluate, method=method, seed=11, budget=19)
    result = run()
    _, best, trace, _ = result
    assert len(trace) == 19
    assert best == min(10, *(row[2] for row in trace))
    assert result == run()


def test_distance_three_cli_replays_exact_weight_winner(tmp_path):
    benchmark_main(['--codes', '7_1_3', '--variants', 'cnot', '--tries', '3',
                    '--samples', '1', '--output', str(tmp_path/'bases')])
    snapshot, = (tmp_path/'bases').rglob('basis.json')
    main([str(snapshot), '--start-route', 'critical_path_first', '--methods', 'greedy',
          '--seeds', '2', '--budget', '8', '--output', str(tmp_path/'results')])
    record, = (tmp_path/'results').rglob('result.json')
    r = json.loads(record.read_text())
    assert r['fault_weight'] == 2 and 'lut_faults_3' not in r and r['lut_faults_1'] == 0
    assert r['best_score'] <= r['start_score'] and r['evaluations'] == 8
    with (record.parent/'trace.csv').open() as f:
        assert len(list(csv.DictReader(f))) == 8
    m = np.array(json.loads(snapshot.read_text())['matrix'], dtype=np.int8)
    b, _, h, _, l, d = load_prep_checks('7_1_3')
    compiled = cat_at_origin(m, d, basis=b, is_perfect_code=True, edge_order=[tuple(e) for e in r['best_edge_order']])
    assert compiled == stim.Circuit.from_file(record.parent/'best.stim')
    counts = lut_fault_counts(make_benchmark_readout(compiled, b, h, l, .001, 0), h, l, LutDecoder(h), max_faults=2)
    assert counts['lut_faults_2'] == r['best_score']
