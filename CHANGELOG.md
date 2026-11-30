# Changelog

## Unreleased

- Added a row-basis objective that counts leading-order logical failures from internal-edge Pauli faults. It weights minimum-weight decoder ties and uses CNOT cost to break ties between bases.
- Added `python -m spidercss.stochastic_benchmark` to compare newly synthesized circuits, deposited circuits from the paper, and custom Stim preparations with idle noise disabled. The runner checks noiseless flags, stabilizers, and logical readout before sampling and resumes from per-circuit shot counts.
- Corrected the notebook's decoding radius for even distances to `(d - 1) // 2`. Decoder reuse now accounts for both the check matrix and the maximum decodable weight.
- Benchmarked eight codes across the five paper routing heuristics at `p = 0.001`, with 200 million shots per distance-three circuit and 500 million per higher-distance circuit. On `49_1_5`, logical-count optimization reduced failures per million accepted shots from 10.34 to 9.07. Acceptance fell from 64.57% to 62.81%. On `9_1_3`, the failure rate increased from 10.72 to 11.27 per million accepted shots.

## v0.1.1 (2026-11-03)

- Raised the paper's simple-code benchmark target from 500 million to one billion shots for distances five and above. Updated the deposited simulation records and comparison plots.

## v0.1.0 (2026-11-02)

- Tagged the Python synthesis, benchmarking, and fault-tolerance verification tools alongside the deposited circuits and interactive web compiler.
