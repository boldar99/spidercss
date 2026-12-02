import numpy as np
import pytest
import stim

from experiments.retiming_ablation import GraphLut, grouped_states
from experiments.distance_nine_ft import DataErrors, check_sector
from experiments.scale_lut_shots import decoder_for_code
from spidercss.utils import load_prep_checks


@pytest.mark.parametrize("code", ["9_1_3", "25_1_5"])
def test_graph_decoder_matches_every_lut_tie(code):
    basis, _, h, _, logicals, _ = load_prep_checks(code)
    table = decoder_for_code(code, basis)
    np.testing.assert_array_equal(GraphLut(h, logicals).batch(np.arange(len(table))), table)


def test_grouped_sampling_with_more_than_64_live_bits():
    circuit = stim.Circuit()
    circuit.append("R", range(67))
    circuit.append("CORRELATED_ERROR", [stim.target_x(q) for q in range(1, 67)], .1)
    circuit.append("X_ERROR", [0], .2)
    circuit.append("M", range(1, 67))
    circuit.append("M", [0])
    circuit.append("OBSERVABLE_INCLUDE", [stim.target_rec(-1)], 0)
    states, counts = grouped_states(circuit, 1, 5_000_000, 12345)
    np.testing.assert_array_equal(states, [0, 1])
    np.testing.assert_allclose(counts / 5_000_000, [.72, .18], atol=.001)


def test_even_distance_ft_verifier_radius_includes_third_fault():
    data = DataErrors(np.eye(6, dtype=np.uint8), np.empty((0, 6), np.uint8))
    groups = {1: {3}, 2: {4}, 3: {8}}
    assert check_sector(groups, data, 6) is None
    assert len(check_sector(groups, data, 6, max_faults=3).faults) == 3


def test_sparse_shortcut_has_same_tie_break_as_matching():
    # For the repetition code of length ten, weight-five complements tie.
    n = 10
    eye = np.eye(n, dtype=np.uint8)
    checks, logicals = eye[:-1] ^ eye[1:], eye[:1]
    decoder = GraphLut(checks, logicals)
    syndromes = np.arange(1 << len(checks), dtype=np.uint64)
    expected = decoder.batch(syndromes)
    decoder.short_data = DataErrors(checks, logicals)
    np.testing.assert_array_equal(decoder.batch(syndromes), expected)
