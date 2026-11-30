# Working on SpiderCSS

SpiderCSS compiles CSS state preparations into Stim circuits. The Python package is the reference for synthesis and simulation. The browser implementation lives in `docs/` and has its own [development guide](docs/AGENTS.md).

## Set up and test

Run these commands from the repository root in a Python 3.11 environment.

```bash
python -m pip install -e . pytest
python -m pytest -q
```

The logical-counter tests compare the optimized count against exhaustive fault enumeration on small codes. The stochastic benchmark tests cover noiseless validation, shot resumption, and decoder-cache selection. Both can run without a production Monte Carlo sweep.

```bash
python -m pytest -q tests/test_optimize_parity_matrix_logicals.py tests/test_stochastic_benchmark.py
```

## Find the relevant code

| Task | Starting point |
| --- | --- |
| Load a code and choose checks for the preparation basis | `load_prep_checks` in `spidercss/utils.py` |
| Score or search row bases | `LogicalFaultCounter` and `row_optimize_matrix` in `spidercss/optimize_parity_matrix.py` |
| Route and extract a circuit from a chosen basis | `cat_at_origin` in `spidercss/cat_at_origin.py` |
| Prepare multiple encoded blocks | `prepare_css_state` in `spidercss/css_state.py` |
| Change operation or idle noise | `make_stim_circ_noisy` in `spidercss/stim_utils.py` |
| Sample, postselect, and decode | `spidercss/benchmark.py` and `spidercss/lut_decoder.py` |

## Run a circuit comparison

For a quick end-to-end check, run the following command. It exercises all five paper routes with a small search budget and shot count.

```bash
python -m spidercss.stochastic_benchmark --codes 7_1_3 --variants cnot logicals deposited --tries 10 --samples 1000 --output out/smoke
python -m spidercss.stochastic_benchmark --codes 7_1_3 --report --output out/smoke
```

`cnot` and `logicals` synthesize circuits with different row-basis objectives. `deposited` loads the exact SpiderCSS circuits archived with the paper. All three use the requested operation error rate and zero idle noise in this runner. The original paper runner, `python -m spidercss.benchmark`, applies idle noise at `p/100`.

Use the same seed, search budget, route list, physical error rate, and decoding policy when comparing objectives. For a new design, pass `--circuit candidate.stim` or call `benchmark_candidate` in a notebook. The runner expects data qubits first and treats preparation measurements as individual flags. Set `--basis` when the candidate uses a different preparation basis from the code's default.

## Interpret and preserve results

- The logical-count objective scores exactly `t + 1` faults on internal edges for `t = (d - 1) // 2`. The Monte Carlo benchmark measures the extracted circuit in its preparation basis. At even distance, the LUT discards syndromes requiring more than `t` corrections.
- Conditional logical error rate is `incorrect / accepted`, where `accepted = shots - flagged - discarded`. Report acceptance and the failure count alongside this rate. When pooling routes within a family, count each noisy-circuit hash once.
- The paper circuits live in `spidercss/assets/circuits/` and the deposited shot records in `spidercss/simulation_results/`. The stochastic runner saves generated circuits and checkpoints under `out/stochastic/` by default. Increase `--samples` to extend a run. Use a fresh `--output` directory when comparing compiler revisions so each revision keeps its own synthesis snapshots.

The [README](README.md) contains the paper reproduction commands and more examples for candidate circuits.
