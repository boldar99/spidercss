# SpiderCSS: Scalable Fault-Tolerant CSS State Preparation

SpiderCSS is a Python package and interactive visual compiler for synthesizing, analyzing, and benchmarking well-ordered fault-tolerant cat states and quantum error correction (QEC) codes, with a primary focus on CSS codes. It provides algorithms for joint causal graph synthesis, dependency scheduling, qubit-reuse-aware circuit extraction, and decoder benchmarking.

For theoretical foundations and benchmark evaluations, see our paper:  
📄 **[SpiderCSS: Scalable Fault-Tolerant CSS State Preparation (arXiv:2610.03714)](https://arxiv.org/abs/2610.03714)**

---

## 🌐 **[https://boldar99.github.io/spidercss](https://boldar99.github.io/spidercss)** 🌐
*Check out the interactive web studio to explore fault-tolerant CSS state synthesis, graph rewrites, and benchmark results directly in your browser without any installation.*

---

## ⚡ Quickstart

### Installation

SpiderCSS requires **Python $\ge 3.10$**.
Clone the repository and install the pinned dependencies into your virtual or Conda environment:

```bash
git clone https://github.com/boldar99/spidercss.git
cd spidercss
pip install -e .
```

### Basic Example: Synthesizing a CSS Code State

Synthesize a fault-tolerant preparation circuit for the Steane $[[7, 1, 3]]$ code with active qubit reuse:

```python
from spidercss.utils import load_qecc
from spidercss.cat_at_origin import cat_at_origin
from spidercss.resource_targets import ReuseTarget

# Load pre-computed Steane [[7, 1, 3]] code
is_self_dual, H_x, H_z, L_x, L_z, d = load_qecc("7_1_3")

# Synthesize circuit optimizing for minimum simultaneous qubits
circuit = cat_at_origin(
    H_x,
    d,
    basis="Z",
    reuse_target=ReuseTarget.QUBITS,
    analyze_hook_errors=True,
)

print(f"Synthesized circuit: {circuit.num_qubits} qubits, {len(circuit)} instruction blocks.")
```

### Multi-Block Logical State Preparation

Prepare an encoded logical Bell pair across two blocks of the $[[7, 1, 3]]$ code:

```python
import stim
from spidercss.css_state import prepare_css_state
from spidercss.resource_targets import ReuseTarget

# Define the logical program: prepare |+> on block 0, |0> on block 1, then apply logical CNOT
logical_bell = stim.Circuit("""
    RX 0
    R 1
    CX 0 1
""")

# Compile into a fault-tolerant physical circuit
bell_circuit = prepare_css_state(
    logical_bell,
    code="7_1_3",
    strategy="global",              # Joint preparation of both code blocks
    reuse_target=ReuseTarget.QUBITS,
)

print(f"Logical Bell circuit synthesized with {bell_circuit.num_qubits} physical qubits.")
```

---

## 📊 Reproducing Paper Results (Table I, Figures & FT Verification)

All pre-synthesized circuits (`spidercss/assets/circuits/SpiderCSS/` and `spidercss/assets/circuits/FAO/`) and Monte Carlo simulation outputs (`spidercss/simulation_results/`) are deposited in the repository.
Circuit generation, Monte Carlo benchmarking, fault-tolerance verification, and table/plot generation are decoupled so you can either regenerate Table I instantaneously from deposited data or run the full pipeline end-to-end.

### 1. Instant Reproduction from Deposited Data (< 5 seconds)

Regenerate the exact LaTeX source for **Table I** and the paper figures in `spidercss/plots/` directly from `spidercss/simulation_results/`:

```bash
# Print the LaTeX source for Table I
python -m spidercss.generate_table

# Regenerate benchmark comparison plots in spidercss/plots/
python -m spidercss.visualize
```

### 2. Exact Fault-Tolerance Verification (~20 seconds)

Verify the fault tolerance ($t = \lfloor d / 2 \rfloor$) of the SpiderCSS state preparation circuits from Table I:

```bash
# Verify all best Table I circuits up to n = 31 qubits (7_1_3 through 31_1_7)
python -m spidercss.fault_tolerance_verification --max_qubits 31

# Or verify specific codes (including X-basis |+> states such as 49_1_5)
python -m spidercss.fault_tolerance_verification --codes 7_1_3 9_1_3 17_1_5 49_1_5
```

### 3. Pre-Generating Deposited Circuits (`generate_circuit.py`)

All three circuit variants per code are deposited in `spidercss/assets/circuits/SpiderCSS/` and `spidercss/assets/circuits/FAO/`:
- `{code}_qubits.stim`: Maximum qubit reuse (`ReuseTarget.QUBITS`, minimizing simultaneous physical qubits).
- `{code}_depth.stim`: Minimum qubit reuse (`ReuseTarget.DEPTH`, minimizing CNOT depth).
- `{code}_{routing_heuristic}.stim` (SpiderCSS) and `{code}_scheduled.stim` (FAO): Scheduled no-reuse circuits used for Monte Carlo logical error rate (LER) and acceptance rate (AR) simulations.

To re-synthesize the circuits from the code parity-check matrices in `spidercss/assets/qeccs/` (using deterministic per-code SHA-256 seeds `int(sha256(code)[:8], 16) % (2**31 - 1)`):

```bash
# Generate circuits for specific codes (e.g. distance 3 and 5 codes; ~10 seconds)
python -m spidercss.generate_circuit --codes 7_1_3 9_1_3 17_1_5 25_1_5

# Generate all 18 benchmark codes across all 5 routing heuristics (~10–15 minutes with 4 workers)
python -m spidercss.generate_circuit --all-heuristics --workers 4

# Or extract the exact scheduled circuits directly from simulation_results/*.json (< 5 seconds)
python -m spidercss.generate_circuit --extract-from-results
```

### 4. Running Monte Carlo Benchmarks (`benchmark.py`)

`spidercss/benchmark.py` loads the pre-generated `.stim` circuits directly from `spidercss/assets/circuits/` (requiring zero circuit synthesis or CP-SAT scheduling at benchmark time) and caches shot counts in `spidercss/simulation_results/{code}_{circuit_hash}.csv`:

```bash
# Benchmark specific codes (hits cached CSV results immediately if requested samples <= cached samples)
python -m spidercss.benchmark --codes 7_1_3 17_1_5 144_12_12

# Run a quick fresh simulation override with custom sample count and error rate (~5 seconds)
python -m spidercss.benchmark --codes 7_1_3 9_1_3 --samples 1000000 --p 0.001

# Benchmark all deposited routing heuristics for selected codes
python -m spidercss.benchmark --codes 17_1_5 25_1_5 --all-heuristics
```

### Comparing circuits under stochastic noise

Run these commands from the checkout. The experiment runner applies the paper's gate, preparation and flag-measurement noise at `p` and appends an ideal data readout. Idle noise defaults to zero. Use `--p-mem 0.00001` at `--p 0.001` to match the paper benchmark. Each noise model has its own shot records.

1. **Screen the row objective across routes.** Both searches see the same sequence of candidate row bases. By default the runner synthesizes the CNOT and logical-count winners with all five paper routing heuristics. Each route uses the same synthesis seed for both objectives. Add `deposited` to rerun the exact archived SpiderCSS circuits under the new noise model, or `fao` to include an available scheduled FaO circuit.

   ```bash
   python -m spidercss.stochastic_benchmark --codes 49_1_5 --variants cnot logicals deposited --samples 1000000 --workers 4
   ```

2. **Try a specific idea.** Supply a bare Stim preparation, or select a subset of routes for synthesis. The data qubits occupy indices `0..n-1`. All intermediate measurements are individual zero-valued flags. The runner checks the noiseless stabilizers, logical readout and flags before sampling. Use `--basis X` or `--basis Z` when a custom circuit prepares a different state from the paper convention.

   ```bash
   python -m spidercss.stochastic_benchmark --codes 49_1_5 --circuit my_candidate.stim --samples 1000000
   python -m spidercss.stochastic_benchmark --codes 49_1_5 --variants logicals --heuristics active_spider_first --tries 2000 --seed 42
   ```

   In a notebook, the same runner accepts an in-memory circuit. The final simulation cell in `notebooks/cat_at_origin.ipynb` uses this entry point.

   ```python
   from spidercss.stochastic_benchmark import benchmark_candidate

   stats = benchmark_candidate(code, circ, name="my_candidate", basis=basis, samples=1_000_000)
   ```

3. **Extend and compare.** Repeat the original command with a larger cumulative shot target to collect the difference. Inspect failures, accepted shots, acceptance rate and the 95% Wilson interval for conditional LER. Identical noisy circuits share a shot cache across labels and have the same hash. For an independent confirmation after selecting a winner, run its saved `.stim` file with a fresh `--output` directory.

   ```bash
   python -m spidercss.stochastic_benchmark --codes 49_1_5 --variants cnot logicals deposited --samples 25000000 --workers 4
   python -m spidercss.stochastic_benchmark --codes 49_1_5 --report
   ```

4. **Measure LER under post-selection.** Pass `--postselect` to accept a shot only if every flag and every stabilizer check in the final preparation-basis readout is zero. Any raw logical flip on an accepted shot counts as a failure. Use `postselect=True` for the same policy in a notebook.

   ```bash
   python -m spidercss.stochastic_benchmark --codes 7_1_3 9_1_3 --variants cnot logicals deposited --samples 200000000 --postselect --workers 4
   python -m spidercss.stochastic_benchmark --codes 7_1_3 9_1_3 --report --postselect
   ```

**Where results live.** The default is `out/stochastic/<code>/<basis>/` under the working directory. The `circuits/` subdirectory stores each generated matrix, objective score, seed, search budget and routed Stim files. Under `p-<rate>/`, the `ler/`, `flags/`, and `postselect/` subdirectories keep separate shot records for each policy. CSVs checkpoint completed batches and per-candidate JSONs preserve the exact circuits and statistics. Use a new output directory to compare compiler revisions while keeping the original synthesis snapshots. Local exploratory results from the older notebook are archived in `spidercss/simulation_results/notebook_with_memory/`. The `mismatched_code/` subfolder holds the two runs whose preparation failed noiseless checks under the recorded code.

#### Which scheduling changes improve LER?

Each reduction below compares logical failures per **accepted** LUT shot against the best of the five original SpiderCSS routes for the same code and noise model. Operation error was `0.001`. The memory runs added idle error `0.00001`. Candidate selection and final measurement used independent samples. The eight-code panel spans distances three through seven. The distance-nine extension tested retiming on four more codes.

| Circuit change | With memory noise | With idle noise disabled |
| --- | --- | --- |
| **Retime independent gates.** Preserve the sequence on every qubit. Among ready operations, prioritise the critical path, ancilla-only work, or the latest operation in the original instruction order. | Lower LER on **11 of 12** codes. On the original eight, the median reduction was **6.1%**. At distance nine the reductions were 23.1% on `49_1_9`, 14.1% on `81_1_9`, and 1.5% on `42_2_9`. The original route won on `41_1_9`. | A retiming has exactly the same LER as its parent. The experiment checks the noisy operation sequence and each CNOT partner on every wire. |
| **Choose the basis, route, and timing together.** Compile equivalent generator sets from the CNOT-count and logical-count searches and neighbouring binary pivot exchanges. Compare all five routes and their independent retimings. | Lower LER on **8 of 8**, with a median reduction of **18.2%**. On `23_1_7` the best circuit used a different basis and the original `joint_resource` order, taking the rate from **273.49 to 143.73** failures per billion accepted shots. | Confirmed reductions on **4 of 8** codes. The gains were 21.4% on `9_1_3`, 23.0% on `25_1_5`, 10.1% on `49_1_5`, and 2.1% on `31_1_7`. |

The two rows use the same reference, so their gains overlap. The references for `41_1_9` and `42_2_9` are the saved catalog circuits. The other ten use the deposited paper circuits. Per-code counts, acceptance and simultaneous 95% intervals are in the [holdout summary](out/stochastic/no-cnot-swaps/summary.json). The [comparison plot](out/stochastic/no-cnot-swaps/reductions.png) also identifies historical winners that failed a state-preparation check.

**Shared-wire CNOT swaps require a new FT check.** Two CNOTs can commute in the ideal circuit while changing where a fault spreads. All 20 distance-nine starting schedules passed both CSS state-preparation checks through four faults. Of 80 sampled single-swap candidates, 29 failed. The earlier memory-noise winners for `49_1_5` and `20_2_6` also failed the conjugate-basis check. Basis and route selection with shared-wire swaps disabled produced verified replacements with LER reductions of 22.8% and 26.0%. [Distance-nine audit and witnesses](out/stochastic/d9-ft-audit/summary.json)

Run the comparisons from the repository root. Each command accepts `--codes` for a smaller run.

```bash
# Retime the five original routes on all twelve codes
python -m experiments.retiming_ablation
# Include the saved row bases on the original eight codes
python -m experiments.retiming_ablation --basis
# Replay the four-fault audit of original and swapped distance-nine circuits
python -m experiments.distance_nine_ft
```

#### How the scheduler scores circuits

The modular port search uses SpiderCat graph-edge responses to track the flags, data readout, and boundary ports flipped by each local Pauli fault. A port is paired with its neighbour's response to an incoming error. The scorer XORs these responses and treats the two ends of a shared CNOT as one physical fault location. A port swap updates only the affected responses. Across 88 tested `49_1_5` swaps, the median incremental low-order score took **0.47 ms**, compared with **53.47 ms** to recount an already compiled circuit. All 966 recorded catalog swap scores agreed with the full recount. [Port model](experiments/modular_faults.py) · [Timing and count comparisons](out/stochastic/modular-faults/catalog-swaps.csv)

The finite-noise benchmark builds one Stim detector error model (DEM) from the full schedule, including idle locations. Each event flips a mask of flags, syndrome bits, and logical bits. A shot is accepted when all flags clear and the LUT decodes the syndrome. An accepted shot fails when the LUT's logical correction disagrees with the raw logical bits. The packaged scheduler propagates probability mass and bounds the effect of omitted states. The retiming experiment uses one binomial draw to split each group of shots with identical partial outcomes, then merges groups with equal outcomes. A group can be discarded as soon as a raised flag has no remaining event that could clear it. For the `49_1_9` memory winner, 20 trillion attempted shots finished in 451,505 distinct states and gave **14.844 failures per billion accepted shots**. [Bounded score](spidercss/lut_route_scoring.py) · [Grouped estimator](experiments/retiming_ablation.py)

**Optimize the schedule for the target noise model.**

Choose `stochastic` to try all five native routes on the supplied row basis and neighboring bases. The scheduler ranks the compiled preparations by conditional LUT LER at the requested operation and idle error rates. Its default moves include shared-wire CNOT exchanges and, with idle noise enabled, reorderings of independent operations. Its feasibility check covers accepted LUT failures in the preparation basis through `(d - 1) // 2` physical faults. The retiming and distance-nine experiments above also check the conjugate sector. The packaged scheduler supports distances three through seven and up to 20 combined syndrome and logical readout bits.

```bash
python -m spidercss.stochastic_benchmark --codes 23_1_7 --variants cnot \
    --heuristics stochastic --p 0.001 --p-mem 0.00001 --estimate-ler \
    --samples 500000000 --workers 4
```

To optimize across several saved row bases and protect a previous winner, use the schedule picker directly. Put the circuit you want to beat first in `--incumbent`. The picker keeps that circuit when it passes its feasibility check and the calculated LER intervals overlap. Use an original incumbent and `--neighbors 0` to disable shared-wire swaps. The three independent retiming policies remain available with idle noise enabled. Increase `--max-states` to spend more scoring time resolving close LERs. The seed defaults to the first snapshot's seed. Nonzero idle rates use a separate `p-<rate>-idle-<rate>/` result directory.

```bash
python -m spidercss.stochastic_scheduling out/stochastic/23_1_7/Z/circuits/*/basis.json \
    --incumbent spidercss/assets/circuits/SpiderCSS/23_1_7_joint_resource.stim \
    --p-mem 0.00001 --rounds 3 --neighbors 0 --pivots 3 --output out/23-memory/winner.stim
python -m spidercss.stochastic_benchmark --codes 23_1_7 --circuit out/23-memory/winner.stim \
    --p-mem 0.00001 --estimate-ler --samples 500000000 --workers 4 --output out/23-memory/validation
```

**What the optimization measures.** With `t = (d - 1) // 2`, the logical score counts weighted configurations of exactly `t + 1` internal-edge Pauli faults. A row or column failure needs distinct faulty boundary qubits on that side. The score adds the two marginal counts and subtracts their all-Y overlap. Each component independently breaks decoder ties uniformly among minimum-weight physical corrections. CNOT cost breaks ties between row bases. The subset enumeration grows as `binom(n, t + 1)` even for a small row-search budget.

The simulation tests the extracted circuit, including flags and faults at other operations, in the prepared logical basis. The default LER policy uses the paper's deterministic minimum-weight LUT. For even distance it discards syndromes requiring more than `t` corrections. In particular, an ambiguous weight-`t + 1` syndrome can contribute to the score and be discarded in the simulation. Use the measured conditional LER and acceptance together when comparing candidates. Hard-code groups default to flag acceptance only. Use `--flags-only` for a cheap screen or `--estimate-ler` when a full LUT is feasible.

**Choose a route on a distance-three basis.** The internal-edge score is fixed once the row basis is chosen. To distinguish routes, the following command propagates faults at the actual circuit operations, including those inside each spider. It calculates conditional LER and acceptance under the full noise model for both the LUT and zero-syndrome post-selection. It also reports the Pauli-weighted counts of failing single faults, pairs and triples on distinct operation locations.

```bash
python -m spidercss.rank_routes out/stochastic/9_1_3/Z/circuits/*/basis.json --restarts 32
```

Each restart changes the routing seed while keeping the saved basis and spider construction fixed. The output under `out/route-ranking/` includes the scores for each named heuristic and the best tested `.stim` circuit for each policy. To find the optimum over **every reachable edge-to-port assignment** with the same no-reuse extractor, enumerate the orders. The search grows rapidly with the number of internal edges.

```bash
python -m experiments.distance_three_routes out/stochastic/9_1_3/Z/circuits/cnot-*/basis.json --workers 6
```

**Optimize the count of exactly `t+1` routed faults.** Use a saved basis and search the ordering of CNOT connections at each spider. A trial swaps consecutive connections on one spider, checks that all spiders admit a common ordering, and recompiles the circuit. The objective counts unflagged LUT logical failures on exactly two distinct operation locations at distance three or three locations at distance five. Each Pauli outcome carries its benchmark noise-channel weight. Lower-weight failures disqualify a candidate.

```bash
python -m spidercss.search_routes out/stochastic/49_1_5/X/circuits/logicals-1000-1665962754/basis.json \
    --start-route sa_sequence_distance --routing-seed 1665962754 \
    --methods greedy anneal --budget 160 --seeds 0 1 2 --workers 3
```

By default the search starts from the best of the five named routes on the snapshot's original seed. The budget counts distinct, feasible port orderings scored per method and seed, including up to 12 common initial probes. Greedy accepts improvements and ties. Annealing can also accept uphill moves, with its initial temperature calibrated to the probes. Use `--methods insertion-greedy` to also try moving a connection several places on one spider, or `walk` for a random-walk control. Each run writes `best.stim`, a replayable edge order in `result.json`, and the score history in `trace.csv` under `out/fault-count-search/`.

**Compare a routing heuristic with a fault-aware port order.** On distance-three and distance-five codes, prefix a critical-path, earliest-start, or active-spider heuristic with `suffix_`. The rule considers the data error that can spread to the remaining ports of a row spider when a fault is hidden by a flag measurement fault. At distance five it also tries each possible additional single-data-qubit flip. It exchanges adjacent row ports when the modeled errors become easier for the LUT to correct, preserving the order on each column spider. The benchmark verifies the original and proposed circuits with the full physical fault counter. It uses the proposal only if it passes the lower-weight checks and strictly reduces the weighted count at exactly `t + 1` faults. Higher fault weights can reverse small improvements at finite physical error rates.

```bash
python -m spidercss.stochastic_benchmark --codes 17_1_5 25_1_5 --variants cnot logicals \
    --heuristics active_spider_first suffix_active_spider_first --estimate-ler \
    --samples 500000000 --workers 4 --output out/suffix-benchmark
```

To reproduce the comparison on existing 1,000-try basis snapshots from the repository root, run `python -m experiments.suffix_ports`. It compares the raw proposal with its starting heuristic and a random control given the same number of legal row-port exchanges. The paired counts, circuit files, and finite-noise LUT bounds are written under `out/stochastic/fault-aware-ports/`. The diagnostic `python -m experiments.trace_port_pairs SNAPSHOT --output DIRECTORY` traces every failing location pair on the saved nine-qubit logical-count basis and replays the masked flag fault before and after a single exchange.

**Score swaps with modular spider fault tables.** The research runner uses SpiderCat's `build_graph_dem` on the fixed no-reuse spider forest. One reference extraction associates each physical Pauli generator with a graph-edge response and a bit for the complementary Pauli on the data output. Each graph response carries a mask of named boundary marks and a mask of measured flags. The JSON keeps the four Pauli generators of an internal CNOT in one channel. The two halves of a connecting CNOT form one channel after wiring. This preserves all 15 equally likely nonidentity outcomes at one physical fault location.

For example, from the repository root with a sibling SpiderCat checkout and saved catalog bases, run

```bash
PYTHONPATH=.:../spidercat python -m experiments.spidercat_masks --codes 9_1_3 18_2_5 49_1_5
PYTHONPATH=.:../spidercat python -m experiments.investigate_modular_swaps --graph --codes 18_2_5 \
    --routes earliest_start_first --cases 10000 --walk-length 0 \
    --output out/stochastic/modular-faults/18-neighborhood.csv \
    --finalists out/stochastic/modular-faults/neighborhood
```

The first command writes one template collection per code under `out/stochastic/modular-faults/templates/`. Each physical generator is stored as a graph-edge index and a complementary data-flip bit. An absent edge means zero spreading response. The local edge table maps an index to boundary marks and measured flags. A separate binding identifies the incident code edges and each flag's position in the assembled readout. Call `PortModel.from_tables(document, checks, logicals)` to project the saved responses into decoder coordinates. `CountCache.changed(model.rewire(edge_order))` returns the exact integer numerators for weights one through the selected maximum (two or three). Divide the weight-`k` numerator by `15**k` for the Pauli-weighted count. The cache is anchored at the saved route and also accepts a cumulative permutation from successive moves.

The second command tries legal adjacent and non-adjacent transpositions on both row and column spiders. It checks each incremental score against fresh circuit propagation and bounds the finite-noise LUT LER of the saved finalist. The tables apply to the recorded spider construction, zero idle noise, the benchmark's gate channels, and its flag convention.

**Inspect and search schedules through distance seven.** On a saved basis, the modular scorer counts accepted LUT failures at exactly `t + 1` distinct physical fault locations. It rejects candidates with a lower-weight failure. The budget counts distinct legal port schedules per run. The dense decoder supports up to 20 combined syndrome and logical bits. The scorer checks its 64-bit arithmetic bound before searching.

Use `--fault-orders auto` to include both `t + 1` and `t + 2` at distances 3 through 5, and just `t + 1` at distances 6 and 7. The default is `--fault-orders 1`. For example,

```bash
PYTHONPATH=.:../spidercat python -m experiments.search_port_schedules \
    --codes 9_1_3 25_1_5 49_1_5 --methods beam --fault-orders auto --p 0.001 \
    --seeds 71 72 73 74 75 --budget 2048 --workers 4 --output out/stochastic/fault-order-depth/runs
```

At uniform operation error probability `p` and zero idle noise, the two-order score is `C[w] + p/(1-p) * C[w+1]`, with `w = t+1`. Each `C[j]` counts distinct sets of faulty locations weighted by their Pauli outcomes. Port swaps preserve the location count, so this score ranks schedules by their joint probability of acceptance and failure from those two orders. For the conditional LER at finite noise, validate the compiled finalists with the LUT and include faults of all orders. The per-weight integer numerators are saved in `best_units_by_weight` starting at weight one. Divide entry `j-1` by `15**j` to recover `C[j]`.

To rank individual swaps and compare uniform annealing, weighted annealing and guided beam search, run

```bash
PYTHONPATH=.:../spidercat python -m experiments.search_port_schedules --codes 49_1_5 \
    --family logicals --route earliest_start_first --methods swaps --seeds 0 \
    --budget 4096 --output out/port-search
PYTHONPATH=.:../spidercat python -m experiments.search_port_schedules --codes 49_1_5 \
    --family logicals --methods sa weighted-sa beam --guide-probability 0.25 \
    --seeds 0 1 2 3 4 --budget 4096 --workers 4 --output out/port-search
```

The `swaps.csv` in the run folder lists legal adjacent and distant transpositions, sorted by the exact change in the Pauli-weighted failure count. Negative deltas improve the schedule. Port indices are zero-based. A budget above the number of legal moves gives the whole neighborhood. The beam reuses the last measured delta for a directed exchange of the same edges in the same spider slots. It orders proposals by this estimate, reserves every fourth proposal for exploration, and scores each new complete schedule exactly before selection. `random-beam` provides the same beam with uniformly shuffled proposals. Setting `--beam-width 1` keeps one continuation per layer.

To optimize all five original route orderings and select one schedule per code, give each route the same basis, seeds and budget. For example,

```bash
PYTHONPATH=.:../spidercat python -m experiments.search_port_schedules --codes 49_1_5 \
    --family logicals --all-routes --methods beam --fault-orders auto --fanout 32 \
    --beam-width 4 --budget 4096 --seeds 81 82 83 --finalists 6 --workers 4 --output out/five-starts
PYTHONPATH=.:../spidercat python -m experiments.rank_port_finalists out/five-starts \
    --projection-bits 16 --workers 4 --output out/five-starts-ranked
```

`--fanout` controls how many new swaps each retained schedule can try per layer. A sequence can accumulate many swaps across layers. At the same total budget, larger fanout usually permits fewer layers. The ranking command evaluates the saved starts and finalists under the full-noise LUT model, reusing results for identical circuit hashes. It selects the smallest upper bound on conditional LER. Its CSV bounds are in failures per billion accepted shots. `overlapping_hashes` counts choices that could still attain the best rate at the available precision. Each selected circuit is saved alongside a `winner.json` that can be passed to `--start-record`.

Weighted annealing (`weighted-sa`) follows one schedule. After shared calibration probes, it attempts a guided proposal with probability `--guide-probability` (default 0.25). Among previously measured improving exchanges available in the current schedule, it samples in proportion to their last measured reduction. The `gain` rule falls back to uniform sampling when those moves are exhausted. With the default `--swap-weights gain-impact`, the fallback first weights a pair of ports by the square root of its mean observed absolute score change, including prior occupants. The unguided part always uses the uniform legal-swap sampler. Each proposed schedule gets an exact score. Both annealers accept improvements and ties, and accept an increase of `delta` with probability `exp(-delta / temperature)`. Setting the guide probability to zero reproduces the ordinary SA trajectory at the same seed.

The `annealed-beam` method uses the same swap proposals and exact scores as the guided beam. It keeps the best child at each layer and draws the remaining beam members without replacement with weights proportional to `exp(-score / temperature)`, using the SA cooling schedule. For a two-stage run, give the first method part of the budget and pass its winning record as the start of the second method.

Each run saves `best.stim`, its port order, exact scores and the best score at intermediate budgets. To refine any saved winner, pass its `result.json` to `--start-record` with the same code and basis family. To check a run independently, use `python -m experiments.verify_port_search out/port-search --output out/port-search/verified.csv`. The verifier propagates faults through the saved Stim circuits and bounds the finite-noise LER in logical failures per billion accepted shots at `p = 0.001` with zero idle noise.

**Measure finite-noise LUT LER on named distance-five routes.** Use the saved basis from the stochastic benchmark and vary the routing seed. The following run evaluates all five named heuristics on each basis, first with the original seed and then with four additional seeds.

```bash
python -m spidercss.rank_routes out/stochastic/49_1_5/X/circuits/*/basis.json --lut-only --restarts 4
```

The output `routes.csv` gives the weighted counts of failing one-, two- and three-location faults, plus lower and upper bounds on the conditional LUT LER at the requested `--p`. The calculation sums all Stim error mechanisms that leave the flags unchanged to all orders. For mechanisms that flip flags, it sums combinations of up to four and bounds the accepted probability left over using 14 flag parities. These are numerical truncation bounds. A route wins the tested set if its upper bound falls below every distinct competitor's lower bound. For a closer comparison, use `--projection-bits 17` or higher. The runner saves the circuit with the lowest upper bound as `best-lut.stim`. The `count_seconds` and `bound_seconds` columns time the two calculations on an already constructed readout.

**Run the catalog scaling sweep.** From the repository root, these commands select codes with `n <= 45` or `d <= 5`, generate the circuits, and run 500 million attempted shots per distinct noisy readout. All codes use the five standard routes on the CNOT-count row basis. At distances three and five the sweep also includes the logical-count row basis and the three checked suffix routes on each basis. All routes for a code use its stable synthesis seed and a 1,000-trial basis search. The paper preparation basis, operation noise of 0.001, zero idle noise, and the benchmark's even-distance LUT cutoff apply throughout.

```bash
python -m experiments.scale_lut
python -m experiments.scale_lut_shots --shots 500000000 --workers 7
python -m experiments.scale_lut_report
```

The sampler draws shots from the circuit's exact Stim detector error model and decodes the packed syndrome with the same minimum-weight tie-break as the raw-measurement benchmark. A shot fails if any decoded logical bit flips. Counts resume from completed chunks in `out/stochastic/catalog-lut-scale/`. The report gives per-circuit acceptance, logical failures per billion accepted shots, Wilson intervals, and matched original-versus-suffix comparisons. The scaling figure measures sampling and decoding time while workers run concurrently.

### 5. Running the Test Suite

```bash
python -m pytest -q
```

---

## 📓 Interactive Notebook Tutorials & Demos

Interactive tutorials and research workflows are located in the [`notebooks/`](notebooks) directory:

| Notebook | Focus & Description | Key Concepts Demonstrated |
| :--- | :--- | :--- |
| **[`cat_at_origin.ipynb`](notebooks/cat_at_origin.ipynb)** | **End-to-End CSS State Preparation**<br>The primary workflow for compiling a CSS code into a fault-tolerant state preparation circuit. | • Parity matrix loading (`load_qecc`)<br>• `cat_at_origin()` synthesis<br>• Safe stabilizer splits & hook-error analysis<br>• Timeline circuit diagrams<br>• Qubit reuse planning (`plan_resource_aware_reuse`) |
| **[`bell_states.ipynb`](notebooks/bell_states.ipynb)** | **Fault-Tolerant Bell State Preparation**<br>Synthesize encoded logical Bell pairs across CSS codes (Steane $[[7,1,3]]$, $[[17,1,5]]$, etc.). | • `prepare_css_state()` high-level API<br>• Comparison: **Global Joint Synthesis** vs. **Local Transversal CNOTs**<br>• Stim simulation & post-selected state verification |
| **[`test_split_cat.ipynb`](notebooks/test_split_cat.ipynb)** | **Well-Ordered Cat State Topologies**<br>Low-level construction and inspection of composite cat states. | • `well_ordered_composite_cat_state_data()`<br>• Forest decomposition & root selection<br>• Causal dependency DAG creation<br>• `CatStateExtractor` extraction |
| **[`circ_to_dag.ipynb`](notebooks/circ_to_dag.ipynb)** | **Stim Circuit to Dependency DAG**<br>Transforming raw quantum circuits into DAG representations. | • Converting Stim operations into NetworkX DAGs<br>• Dependency analysis & topological visualization |

---

## 🗺️ Codebase Navigation Guide

If you are exploring the source code or building upon SpiderCSS, here is a map of the key modules and their responsibilities:

```
spidercss/
├── cat_at_origin.py                  # Primary entrypoint: end-to-end cat-at-origin state synthesis
├── css_state.py                      # Multi-block logical CSS state compiler (prepare_css_state)
├── well_ordered_cat_state.py         # Fault-tolerant cat-state topologies with hook-error bounds
├── joint_extraction_planner.py       # Algorithm 1 joint graph synthesis & bipartite scheduling
├── spider_leg_matcher.py             # Bipartite matching & causal dependency resolution
├── circuit_extraction.py             # Circuit extraction engine (CatStateExtractor & StimBuilder)
├── qubit_reuse.py                    # Qubit reuse models & schedule compaction algorithms
├── resource_scheduling.py            # Heuristic & ILP schedulers (decross_greedy, min_qubits, etc.)
├── resource_targets.py               # ReuseTarget definitions (NONE, DEPTH, QUBITS, BALANCED)
├── optimize_parity_matrix.py         # Parity check matrix Gaussian elimination & basis optimizer
├── hook_errors.py                    # Safe stabilizer split analysis & fault-propagation tracking
├── stim_utils.py                     # Stim circuit utilities, CNOT depth, and gate layer calculation
├── generate_circuit.py               # Synthesizes and deposits SpiderCSS & FAO circuits (.stim)
├── benchmark.py                      # Monte Carlo threshold & LER/AR simulations from deposited circuits
├── fault_tolerance_verification.py   # Exact combinatorial & ILP fault-tolerance verification (verify_ftsp)
├── generate_table.py                 # Generates the LaTeX source for Table I from simulation_results/
├── visualize.py                      # Parses simulation_results/ and renders paper figures to plots/
├── lut_decoder.py                    # Fast lookup-table decoder for code-capacity syndrome decoding
├── draw.py                           # Graph, DAG, and circuit diagram visualizers
├── assets/circuits/                  # Deposited .stim circuits for SpiderCSS and Flag at Origin (FAO)
├── assets/qeccs/                     # Library of pre-computed CSS codes (FAO, MQT, and miscellaneous families)
└── simulation_results/               # Deposited Monte Carlo simulation JSON summaries and CSV shot caches
```

---

## 📂 Repository Structure

- [`spidercss/`](spidercss) — Core Python library (state synthesis, graph matcher, circuit extraction, decoders, assets).
- [`notebooks/`](notebooks) — Jupyter notebooks demonstrating research workflows, tutorials, and figures.
- [`tests/`](tests) — Python test suite (`pytest`).
- [`docs/`](docs) — Interactive companion website.

---

## 📜 Citation & License

If you use SpiderCSS in your research, please cite our paper ([arXiv:2610.03714](https://arxiv.org/abs/2610.03714)):

```bibtex
@misc{poor2026spidercssscalablefaulttolerantcss,
  title={SpiderCSS: Scalable Fault-Tolerant CSS State Preparation}, 
  author={Po{\'o}r, Boldizs{\'a}r and Andrey Boris Khesin and Sarah Meng Li and Benjamin Rodatz and John van de Wetering and Richie Yeung},
  year={2026},
  eprint={2610.03714},
  archivePrefix={arXiv},
  primaryClass={quant-ph},
  url={https://arxiv.org/abs/2610.03714},
}
```

This project is licensed under the Apache 2.0 License. See [LICENSE.txt](LICENSE.txt) for details.
