import numpy as np
import pytest

from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.port_routing import SuffixPortRule, physical_score
from spidercss.spider_leg_matcher import port_chains
from spidercss.stochastic_benchmark import route_basis
from spidercss.utils import load_prep_checks


# The saved logical-count basis of [[9,1,3]]. Row zero's flag routes to data 3 and 6.
NINE = np.array([
    [0,0,0,1,1,0,1,0,1],
    [0,1,1,0,1,1,0,0,0],
    [0,0,0,1,1,0,1,1,0],
    [1,0,1,0,1,1,0,0,0],
], dtype=np.int8)


def test_suffix_exchange_predicts_the_masked_flag_and_preserves_column_orders():
    basis, _, checks, _, logicals, d = load_prep_checks('9_1_3')
    decoder = LutDecoder(checks)
    rule = SuffixPortRule(NINE, checks, logicals, decoder, d)
    # Nonpivot column indices 1, 2, 4 correspond to physical data 3, 4, 6.
    assert rule.risk[rule.columns[1] ^ rule.columns[4]] == 1
    assert rule.risk[rule.columns[2] ^ rule.columns[4]] == 0
    _, compile_route = prepare_cat_routing(NINE, d, basis=basis, analyze_hook_errors=True)
    original, start = compile_route('critical_path_first')
    proposed, moves = rule.apply(start)
    assert moves and port_chains(start)[4:] == port_chains(proposed)[4:]
    assert rule.apply(proposed) == (proposed, [])
    circ = route_basis('9_1_3', basis, NINE, d, 'suffix_critical_path_first', 0, None)
    assert circ == compile_route(edge_order=proposed)[0]
    assert physical_score(original, basis, checks, logicals, decoder, d) == pytest.approx(15.146666667)
    assert physical_score(circ, basis, checks, logicals, decoder, d) == pytest.approx(7.786666667)


def test_checked_suffix_keeps_the_original_on_a_worse_full_count(monkeypatch):
    from spidercss import port_routing
    basis, _, checks, _, logicals, d = load_prep_checks('9_1_3')
    _, compile_route = prepare_cat_routing(NINE, d, basis=basis, analyze_hook_errors=True)
    original, _ = compile_route('critical_path_first')
    scores = iter([8,9])
    monkeypatch.setattr(port_routing, 'physical_score', lambda *args: next(scores))
    assert port_routing.checked_suffix_route(compile_route, 'critical_path_first', NINE, basis, checks, logicals, d) == original
    assert next(scores, None) is None
