import json

import numpy as np
import pytest
import stim

from spidercss import benchmark
from spidercss.stim_utils import make_stim_circ_noisy
from spidercss.stochastic_benchmark import benchmark_candidate, main
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, load_SpiderCSS_circ


def test_only_idle_channel_is_removed():
    prep = stim.Circuit("R 0 1 2\nH 0\nCX 0 1\nM 1")
    paper, _ = make_stim_circ_noisy(prep, 0.01, True)
    no_idle, _ = make_stim_circ_noisy(prep, 0.01, True, p_mem=0)
    assert "DEPOLARIZE1(0.0001)" in str(paper)
    filtered = stim.Circuit()
    for op in paper:
        if op.name != "DEPOLARIZE1" or op.gate_args_copy() != [0.0001]:
            filtered.append(op)
    assert filtered == no_idle
    assert all(gate in str(no_idle) for gate in ("DEPOLARIZE1(0.01)", "DEPOLARIZE2(0.01)", "X_ERROR(0.01)"))


def test_custom_input_resume_and_separation(tmp_path):
    circ = load_SpiderCSS_circ("7_1_3")
    def run(samples, **kwargs):
        return benchmark_candidate("7_1_3", circ, p=0, samples=samples, output=tmp_path, **kwargs)

    assert run(15)["total_incorrect"] == 0
    stats = run(30, name="same-circuit")
    assert stats["num_samples"] == 30
    assert stats["acceptance_rate"] == 1
    assert stats["p_mem"] == 0
    assert run(3)["num_samples"] == 30
    assert run(5, estimate_ler=False)["num_samples"] == 5
    csv = next((tmp_path / "7_1_3" / "Z" / "p-0.0" / "ler").glob("*.csv"))
    assert [line.split(",")[0] for line in csv.read_text().splitlines()[1:]] == ["15", "15"]


def test_invalid_custom_inputs_rejected_before_sampling(tmp_path):
    # Encoded |0> measured as |+> has a random logical readout.
    with pytest.raises(ValueError, match="nondeterministic"):
        benchmark_candidate("7_1_3", load_SpiderCSS_circ("7_1_3"), basis="X", output=tmp_path)
    with pytest.raises(ValueError, match="complementary stabilizer"):
        benchmark_candidate("7_1_3", stim.Circuit("R 0 1 2 3 4 5 6"), output=tmp_path)
    with pytest.raises(ValueError, match="Unsupported instruction"):
        benchmark_candidate("7_1_3", stim.Circuit("X_ERROR(0.1) 6"), output=tmp_path)
    assert not list(tmp_path.rglob("*.csv"))


def test_switching_decoder_weight_and_check_matrix(tmp_path):
    circ = load_SpiderCSS_circ("7_1_3")
    from spidercss.utils import load_prep_checks
    _, row, col, _, lz, _ = load_prep_checks("7_1_3")
    for h, cutoff in [(col, 0), (col, 1), (col[::-1], 1)]:
        benchmark.run_simulation("7_1_3", "test", circ, circ, row, h, lz, cutoff, 0, 2,
                                 True, None, None, None, None, p_mem=0, results_dir=tmp_path)
        assert benchmark._G_DECODER.max_weight == cutoff
        np.testing.assert_array_equal(benchmark._G_DECODER.H, h)
    assert len(list(tmp_path.glob("*.csv"))) == 3


def test_cli_generates_all_routes_resumes_and_reports(tmp_path, capsys):
    args = ["--codes", "7_1_3", "--output", str(tmp_path), "--tries", "3", "--p", "0"]
    main([*args, "--samples", "8"])
    main([*args, "--samples", "12"])
    saved = [json.loads(p.read_text()) for p in tmp_path.rglob("*_lut-full.json")]
    assert len(saved) == 2 * len(BENCHMARK_ROUTING_HEURISTICS)
    assert all(s["num_samples"] == 12 and s["total_incorrect"] == 0 for s in saved)
    main([*args, "--report"])
    assert "Wilson interval" in capsys.readouterr().out
