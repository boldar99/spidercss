from functools import reduce
from itertools import combinations, product
from operator import xor

import numpy as np
import pytest

from experiments.modular_faults import CountCache


@pytest.mark.parametrize("weight", [2, 3])
def test_signed_swap_counts_match_distinct_location_enumeration(weight):
    # Bits 0,1 encode the LUT state. Bits 2,3 are two different flags.
    # Some faults are silent, some already fail at weight one, and some mask flags.
    bad = np.array([False, True, False, True])
    locations = [(4,), (1, 2), (1, 8, 0, 4), (5, 0), (8,), (0, 0)]
    changes = {0: (1,), 2: (12, 0, 4, 5), 3: (4, 5)}

    def brute(channels):
        outcomes = []
        for generators in channels:
            masks = [
                reduce(xor, (g for i, g in enumerate(generators) if bits & (1 << i)), 0)
                for bits in range(1, 1 << len(generators))
            ]
            outcomes.append(masks * (15 // len(masks)))
        return tuple(
            sum(
                1
                for selected in combinations(outcomes, k)
                for terms in product(*selected)
                if (v := reduce(xor, terms)) < len(bad) and bad[v]
            )
            for k in range(1, weight + 1)
        )

    cache = CountCache(locations, bad, weight)
    assert cache.totals == brute(locations)
    after = [changes.get(i, old) for i, old in enumerate(locations)]
    assert cache.changed(changes) == brute(after)
    assert cache.changed({}) == brute(locations)


def test_serialized_spider_tables_replay_port_swaps():
    import json
    import random

    pytest.importorskip("spidercat.fault_analysis")
    from experiments.investigate_modular_swaps import sample_swaps, signature_check
    from experiments.modular_faults import PortModel
    from experiments.spidercat_masks import graph_check
    from spidercss.benchmark import make_benchmark_readout
    from spidercss.cat_at_origin import prepare_cat_routing
    from spidercss.lut_decoder import LutDecoder
    from spidercss.lut_route_scoring import _lut_masks, lut_fault_counts
    from spidercss.utils import load_prep_checks

    basis, matrix, checks, _, logicals, d = load_prep_checks("9_1_3")
    groups, compile_route = prepare_cat_routing(matrix, d, basis=basis, analyze_hook_errors=True)
    original, order, document, _ = graph_check(
        compile_route, {"heuristic": "critical_path_first"}, matrix, basis, checks, logicals, groups
    )
    model = PortModel.from_tables(json.loads(json.dumps(document)), checks, logicals)
    decoder = LutDecoder(checks)
    _, bad = _lut_masks(checks, logicals, decoder)
    cache = CountCache(model.locations, bad, 2)
    signature_check(
        original,
        make_benchmark_readout(original, basis, checks, logicals, 0.001, 0),
        model,
        checks,
        logicals,
    )
    proposals = list(sample_swaps(order, groups, model.row_chains, random.Random(17), 3))
    assert any("distant" in case[0] for case in proposals)
    for *_, candidate in proposals:
        circuit, _ = compile_route(edge_order=candidate)
        ref = lut_fault_counts(
            make_benchmark_readout(circuit, basis, checks, logicals, 0.001, 0),
            checks,
            logicals,
            decoder,
            max_faults=2,
        )
        assert cache.changed(model.rewire(candidate)) == tuple(
            round(ref[f"lut_faults_{k}"] * 15**k) for k in (1, 2)
        )
