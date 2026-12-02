# Working on SpiderCSS

SpiderCSS compiles CSS state preparations into Stim circuits. The Python package is the reference for synthesis and simulation. The browser implementation lives in `docs/` and has its own [development guide](docs/AGENTS.md).

## Set up and test

Run these commands from the repository root in a Python 3.11 environment.

```bash
python -m pip install -e . pytest
python -m pytest -q
```

The logical-counter tests compare the optimized count against exhaustive enumeration on small codes. The scheduling tests cover bounded LER scoring, modular port rewiring, deterministic FT witnesses, grouped sampling, and LUT tie-breaking. To run the graph-derived port-table test, make a SpiderCat checkout providing `spidercat.fault_analysis.build_graph_dem` importable. That test skips when the module is unavailable.

```bash
python -m pytest -q tests/test_optimize_parity_matrix_logicals.py tests/test_stochastic_benchmark.py tests/test_stochastic_scheduling.py tests/test_modular_faults.py tests/test_distance_nine_ft.py tests/test_retiming_ablation.py
```

## Find the relevant code

| Task | Starting point |
| --- | --- |
| Load a code and choose checks for the preparation basis | `load_prep_checks` in `spidercss/utils.py` |
| Score or search row bases | `LogicalFaultCounter` and `row_optimize_matrix` in `spidercss/optimize_parity_matrix.py` |
| Route and extract a circuit from a chosen basis | `cat_at_origin` in `spidercss/cat_at_origin.py` |
| Choose a SpiderCSS preparation by conditional LUT LER at the target noise | `optimize_stochastic_schedule` in `spidercss/stochastic_scheduling.py` |
| Rewire a port, propagate local Pauli responses, or update a low-order count | `PortModel` and `CountCache` in `experiments/modular_faults.py` |
| Check both state-preparation sectors and replay an unflagged fault | `check_sector` and `explain` in `experiments/distance_nine_ft.py` |
| Repeat the swap-free comparison and decode grouped shots | `Trial` and `grouped_states` in `experiments/retiming_ablation.py` |
| Prepare multiple encoded blocks | `prepare_css_state` in `spidercss/css_state.py` |
| Change operation or idle noise | `make_stim_circ_noisy` in `spidercss/stim_utils.py` |
| Sample, postselect, and decode | `spidercss/benchmark.py` and `spidercss/lut_decoder.py` |

## Run a circuit comparison

For a quick end-to-end check, run the following command. It exercises all five paper routes with a small search budget and shot count.

```bash
python -m spidercss.stochastic_benchmark --codes 7_1_3 --variants cnot logicals deposited --tries 10 --samples 1000 --output out/smoke
python -m spidercss.stochastic_benchmark --codes 7_1_3 --report --output out/smoke
```

`cnot` and `logicals` synthesize circuits with different row-basis objectives. `deposited` loads the exact SpiderCSS circuits archived with the paper. Idle noise defaults to zero. At operation error `0.001`, use `--p-mem 0.00001` for the paper's memory-noise model. For generated circuits, `--heuristics stochastic` searches under the same model used to collect shots. The standalone scheduler accepts multiple basis snapshots and previously compiled SpiderCSS incumbents.

Use the same seed, search budget, route list, physical error rate, and decoding policy when comparing objectives. For a new design, pass `--circuit candidate.stim` or call `benchmark_candidate` in a notebook. The runner expects data qubits first and treats preparation measurements as individual flags. Set `--basis` when the candidate uses a different preparation basis from the code's default.

## Interpret and preserve results

- The logical-count objective scores exactly `t + 1` faults on internal edges for `t = (d - 1) // 2`. The Monte Carlo benchmark measures the extracted circuit in its preparation basis. At even distance, the LUT discards syndromes requiring more than `t` corrections.
- Conditional logical error rate is `incorrect / accepted`, where `accepted = shots - flagged - discarded`. Report acceptance and the failure count alongside this rate. When pooling routes within a family, count each noisy-circuit hash once.
- The paper circuits live in `spidercss/assets/circuits/` and the deposited shot records in `spidercss/simulation_results/`. The stochastic runner saves generated circuits and checkpoints under `out/stochastic/` by default. Increase `--samples` to extend a run. Use a fresh `--output` directory when comparing compiler revisions so each revision keeps its own synthesis snapshots.
- For a swap-free study, start from original heuristic routes or original routes compiled on an alternative row basis. An incumbent can already contain swaps. In the standalone scheduler, `--neighbors 0` disables new shared-wire exchanges. Check the operation sequence and CNOT partners on each qubit when attributing a change to retiming alone.
- Qualify FT claims with both the primary and conjugate state-preparation checks at the stated fault budget and noise model. The packaged scheduler checks the preparation-basis LUT. The swap-free experiment checks both sectors for its finalists. Keep the larger distance-nine audit separate from the packaged scheduler's distance-three through distance-seven support.
- Use `python -m experiments.retiming_ablation --codes 49_1_9` for a single distance-nine comparison and `python -m experiments.retiming_ablation --basis --codes 23_1_7` for a basis-and-route comparison. The basis arm reads the saved `native-pivot-retiming/basis/<code>/index.csv`, its circuit paths and `starts.csv` under `out/stochastic/`. Report performance against the best of the five original routes in the same noise model using independent holdout counts. The [published summary](out/stochastic/no-cnot-swaps/summary.json) includes the route names, seeds, counts and interval convention.

The [README](README.md) contains the paper reproduction commands and more examples for candidate circuits.
