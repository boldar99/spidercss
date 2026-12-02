import numpy as np
import pytest
import stim

from experiments.scale_lut_shots import build_logical_lut, decode_batch, pack_columns
from spidercss.benchmark import _append_flag_detectors, _simulate_batch, make_benchmark_readout
from spidercss.lut_decoder import LutDecoder
from spidercss.optimize_parity_matrix import cnot_cost, minimum_number_of_flags
from spidercss.utils import load_prep_checks, load_SpiderCSS_circ


@pytest.mark.parametrize('code', ['7_1_3', '9_1_3', '16_6_4', '20_2_6', '32_20_4'])
def test_compact_lut_preserves_minimum_weight_ties_and_even_distance_cutoff(code):
    _, _, h, _, l, d = load_prep_checks(code)
    cutoff = None if d % 2 else (d-1)//2
    lut = build_logical_lut(pack_columns(h), pack_columns(l), len(h), h.shape[1] if cutoff is None else cutoff)
    bits = (np.arange(1 << len(h))[:, None] >> np.arange(len(h))) & 1
    corrections, valid = LutDecoder(h, cutoff).batch_decode_z(bits)
    expected = ((corrections @ l.T) % 2) @ (1 << np.arange(len(l)))
    assert np.array_equal(lut, np.where(valid, expected, -1))


@pytest.mark.parametrize('code', ['7_1_3', '17_1_5', '20_2_6', '49_1_5'])
def test_packed_decoding_matches_raw_decoding_shot_for_shot(code):
    basis, _, checks, _, logicals, d = load_prep_checks(code)
    readout = make_benchmark_readout(load_SpiderCSS_circ(code, 'active_spider_first'),
                                    basis, checks, logicals, .03, 0)
    cutoff = None if d % 2 else (d-1)//2
    samples = readout.compile_sampler(seed=7921).sample(10000)

    class Replay:
        def sample(self, size):
            assert size == len(samples)
            return samples

    expected = _simulate_batch(len(samples), sampler=Replay(), h_transpose=checks.T.astype(np.uint8),
                               l_transpose=logicals.T.astype(np.uint8), decoder=LutDecoder(checks, cutoff))
    _append_flag_detectors(readout, checks.shape[1])
    det, obs = readout.compile_m2d_converter().convert(measurements=samples, separate_observables=True,
                                                      bit_packed=True)
    lut = build_logical_lut(pack_columns(checks), pack_columns(logicals), len(checks),
                            checks.shape[1] if cutoff is None else cutoff)
    assert decode_batch(det, obs, len(checks), lut) == expected[1:]


def test_distance_two_basis_cost_is_defined_for_an_unsigned_matrix():
    assert minimum_number_of_flags(8, 0) == 0
    assert cnot_cost(np.ones((1, 8), dtype=np.uint8), 0) == 7


def test_packed_twenty_logical_output_counts_one_failure_per_accepted_block():
    checks = np.array([[1,0],[0,1]], dtype=np.int32)
    logicals = np.zeros((20,2), dtype=np.int32)
    logicals[19,1] = 1
    lut = build_logical_lut(pack_columns(checks), pack_columns(logicals), 2, 1)
    # In order: correct a high logical bit, fail on two logical bits, flag, out-of-radius syndrome.
    detections = np.array([[2],[0],[4],[3]], dtype=np.uint8)
    observables = np.array([[0,0,8],[1,0,8],[1,0,0],[1,0,0]], dtype=np.uint8)
    assert decode_batch(detections, observables, 2, lut) == (1,1,1)


@pytest.mark.parametrize('code', ['24_4_5','41_1_9'])
def test_repaired_catalog_operators_complete_the_advertised_css_code(code):
    import galois
    _, hx, hz, lx, lz, _ = load_prep_checks(code)
    n, k, _ = map(int,code.split('_'))
    rank = lambda a: np.linalg.matrix_rank(galois.GF(2)(a))
    assert n-rank(hx)-rank(hz) == k
    assert not (hx @ hz.T % 2).any()
    assert not (hx @ lz.T % 2).any() and not (hz @ lx.T % 2).any()
    np.testing.assert_array_equal(lx @ lz.T % 2, np.eye(k))
