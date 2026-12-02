from itertools import combinations, product

import numpy as np
import pytest

from experiments.modular_faults import channel
from experiments.port_search_score import FaultOrderObjective, RouteScorer


def test_two_order_score_uses_physical_odds_and_rejects_lower_weight_failures():
    from fractions import Fraction

    one = FaultOrderObjective(3)
    both = FaultOrderObjective(3, orders=2, p=0.001)
    assert one.score((0, 0, 11)) == 11
    counts = (0, 0, 11, 800)
    assert Fraction(both.score(counts), both.divisor) == (
        Fraction(11, 15**3) + Fraction(1, 999) * Fraction(800, 15**4)
    )
    assert both.score((0, 0, 12, 0)) < both.score((0, 0, 11, 15000))
    assert both.score((0, 1, 11, 0)) == float("inf")
    with pytest.raises(ValueError):
        FaultOrderObjective(4, orders=2)


def test_compiled_quartets_exclude_revisits_when_triples_can_fail():
    import stim
    from experiments.verify_port_search import verified_units
    from spidercss.lut_decoder import LutDecoder

    # Five-bit repetition code. Every three-bit and four-bit flip fails the majority LUT.
    h = np.eye(4, 5, dtype=np.uint8) ^ np.eye(4, 5, k=1, dtype=np.uint8)
    logical = np.array([[1, 0, 0, 0, 0]], dtype=np.uint8)
    circ = stim.Circuit("R 0 1 2 3 4\nX_ERROR(0.001) 0 1 2 3 4\nM 0 1 2 3 4")
    for i in range(4):
        circ.append("DETECTOR", [stim.target_rec(i - 5), stim.target_rec(i - 4)])
    circ.append("OBSERVABLE_INCLUDE", [stim.target_rec(-5)], 0)
    assert verified_units(circ, h, logical, LutDecoder(h), 3, 4) == (0, 0, 10 * 15**3, 5 * 15**4)


def enumerate_scores(locations, bad, weight):
    totals = []
    for k in range(1, weight + 1):
        n = 0
        for chosen in combinations(locations, k):
            for terms in product(*(channel(loc) for loc in chosen)):
                mask = 0
                mass = 1
                for x, w in terms:
                    mask ^= x
                    mass *= w
                if mask < len(bad) and bad[mask]:
                    n += mass
        totals.append(n)
    return tuple(totals)


@pytest.mark.parametrize("flag", [1 << 31, 1 << 83, 1 << 132])
@pytest.mark.parametrize("weight", [2, 3, 4])
def test_four_fault_contraction_with_collisions_and_nonzero_lower_weights(flag, weight):
    bad = np.array([False, True, True, False])
    locations = [(1, flag), (flag,), (3, 2, flag, 0), (0, 0), (flag ^ 2, 3), (1,), (2, flag << 1)]
    cache = RouteScorer(locations, bad, weight)
    assert cache.count({}) == enumerate_scores(locations, bad, weight)
    changes = {0: (1, 2), 5: (flag ^ 1,)}
    after = [changes.get(i, old) for i, old in enumerate(locations)]
    assert cache.count(changes) == enumerate_scores(after, bad, weight)


@pytest.mark.parametrize("method", ["sa", "weighted-sa", "beam", "annealed-beam", "random-beam"])
def test_equal_unique_budget_and_replayable_moves(method):
    import random

    from experiments.search_port_schedules import Search
    from spidercss.spider_leg_matcher import linearize, port_chains

    start = tuple((0, j) for j in range(5))

    def trial():
        search = Search.__new__(Search)
        search.start = search.best = port_chains(start)
        search.start_value = search.best_value = 10
        search.best_depth = search.max_depth = 0
        search.depths = {search.start: 0}
        search.scores = {search.start: 10}
        search.moves = [(0, i, j) for i in range(5) for j in range(i + 1, 5)]
        search.budget = 48
        search.rng = random.Random(3)

        def evaluate(state, order, depth):
            assert port_chains(order) == state
            indices = [j for _, j in state[0]]
            score = sum(indices[a] < indices[b] for a in range(5) for b in range(a + 1, 5))
            search.scores[state] = score
            if score < search.best_value:
                search.best, search.best_value = state, score
            return score

        search.evaluate = evaluate
        search.run(method)
        assert len(search.scores) == search.budget + 1
        assert search.best_value == min(search.scores.values())
        return linearize(search.best), search.scores

    assert trial() == trial()


@pytest.fixture(scope="module")
def routing_fixture():
    pytest.importorskip("spidercat.fault_analysis")
    from experiments.modular_faults import PortModel
    from experiments.spidercat_masks import graph_check
    from spidercss.cat_at_origin import prepare_cat_routing
    from spidercss.lut_decoder import LutDecoder
    from spidercss.lut_route_scoring import _lut_masks
    from spidercss.utils import load_prep_checks

    basis, matrix, checks, _, logicals, d = load_prep_checks("9_1_3")
    groups, compile_route = prepare_cat_routing(matrix, d, basis=basis, analyze_hook_errors=True)
    bad = _lut_masks(checks, logicals, LutDecoder(checks))[1]

    def bind(order):
        _, order, doc, _ = graph_check(
            compile_route, {"edge_order": order}, matrix, basis, checks, logicals, groups
        )
        return order, PortModel.from_tables(doc, checks, logicals), bad

    return groups, bind


def test_sweep_exact_legal_swap_deltas(routing_fixture):
    import random

    from experiments.investigate_modular_swaps import sample_swaps
    from experiments.search_port_schedules import Search

    groups, bind = routing_fixture
    order, model, bad = bind(sorted(groups, key=lambda e: (groups[e], e)))
    search = Search(order, model, bad, 2, budget=1000, seed=3)
    search.run("swaps")
    expected = {}
    for _, s, i, j, alt in sample_swaps(order, groups, model.row_chains, random.Random(5), 1000):
        low, score = search.scorer.count(model.rewire(alt))
        key = search.start[s][i], search.start[s][j], i, j
        expected[key] = None if low else score - search.start_value
    actual = {
        (r["first_edge"], r["second_edge"], r["port_i"], r["port_j"]): r["delta_units"]
        for r in search.swap_rows
    }
    assert actual == expected
    assert search.evaluations == len(expected)
    assert search.best_value == search.start_value + min(v for v in expected.values() if v is not None)


def test_carried_gain_can_change_sign_and_is_rechecked():
    from collections import Counter
    from types import SimpleNamespace

    from experiments.search_port_schedules import Search, gain_key

    # Two legal exchanges on disjoint rows with an explicit interaction term.
    order = ((0, 0), (0, 1), (1, 2), (1, 3))
    model = SimpleNamespace(
        locations=[(0,)], row_chains=2, groups=dict.fromkeys(order, 0), rewire=lambda order: {}
    )
    search = Search(order, model, np.array([False, True]), 2, 10, 0)
    search.scores[search.start] = search.start_value = search.best_value = 20

    def evaluate(state, order, depth):
        x = int(state[0][0] == (0, 1))
        y = int(state[1][0] == (1, 3))
        value = 20 - 5 * x - 3 * y + 8 * x * y
        search.scores[state] = value
        return value

    search.evaluate = evaluate
    search.gains, search.predictions = {}, Counter()
    a, b = (0, 0, 1), (1, 0, 1)
    search.try_move(search.start, a)
    changed, value = search.try_move(search.start, b)
    assert search.gains[gain_key(changed, a)] == -5
    final, combined = search.try_move(changed, a)
    assert combined - value == 3
    assert search.predictions["predicted_improving"] == 1
    assert search.predictions["confirmed_improving"] == 0
    assert search.gains[gain_key(final, a)] == -3


@pytest.mark.parametrize("rule", ["gain", "gain-impact"])
def test_zero_guidance_replays_ordinary_sa(routing_fixture, rule):
    from experiments.search_port_schedules import Search

    groups, bind = routing_fixture
    args = bind(sorted(groups, key=lambda edge: (groups[edge], edge)))
    baseline = Search(*args, weight=2, budget=96, seed=7)
    weighted = Search(*args, weight=2, budget=96, seed=7)
    baseline.run("sa")
    weighted.run("weighted-sa", guide_probability=0, swap_weights=rule)
    assert list(baseline.scores.items()) == list(weighted.scores.items())
    assert weighted.best == baseline.best


def test_weighted_proposals_respect_magnitude_and_eligibility():
    import random
    from collections import Counter

    from experiments.search_port_schedules import Search, gain_key

    search = Search.__new__(Search)
    search.rng = random.Random(11)
    state = (tuple((0, i) for i in range(4)),)
    small, large, ineligible, unknown = [(0, 0, 1), (0, 0, 2), (0, 0, 3), (0, 1, 3)]
    search.moves = [small, large, ineligible, unknown]
    search.gains = {
        gain_key(state, move): -gain for move, gain in [(small, 1), (large, 4), (ineligible, 90)]
    }
    search.predictions = Counter()
    search.slot_impacts = {}
    search.try_move = lambda _, move: None if move == ineligible else move
    search.step = lambda _: unknown
    draws = Counter(search.weighted_step(state, 1) for _ in range(4000))
    assert set(draws) == {small, large}
    assert 0.77 < draws[large] / 4000 < 0.83
    search.gains.clear()
    assert search.weighted_step(state, 1) == unknown
    search.slot_impacts = {small: (4, 1), large: (144, 4), ineligible: (6400, 1)}
    draws = Counter(search.weighted_step(state, 1) for _ in range(4000))
    assert set(draws) == {small, large}
    assert 0.72 < draws[large] / 4000 < 0.78
    assert search.predictions["impact_proposals"] == 4000


def test_annealed_beam_retains_elite_and_samples_other_children_without_replacement():
    import random
    from collections import Counter

    from experiments.search_port_schedules import Search

    search = Search.__new__(Search)
    search.rng = random.Random(4)
    search.scores = {"root": 0}
    search.budget = 128
    children = [("elite", 0), ("near", 1), ("far", 2)]
    draws = Counter()
    for _ in range(3000):
        first, second = search.survivors(children.copy(), width=2, scale=1)
        assert first == "elite"
        draws[second] += 1
    # The initial temperature gives a one-unit disadvantage half the weight.
    assert 0.63 < draws["near"] / 3000 < 0.70
    assert set(draws) == {"near", "far"}
    assert search.survivors(children.copy(), width=1, scale=1) == ["elite"]
