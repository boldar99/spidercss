"""Trace exact two-location LUT failures across a single port exchange on [[9,1,3]]."""
import argparse
import csv
import json
import random
from collections import Counter
from itertools import combinations
from pathlib import Path
from unittest.mock import patch

import numpy as np
import stim

from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.circuit_extraction import CatStateExtractor
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import _lut_masks, location_signatures, lut_fault_counts
from spidercss.search_routes import linearize, port_chains
from spidercss.utils import load_prep_checks


def labeled_circuit(compile_route, **kwargs):
    """Recover stable spider ownership across the final no-reuse qubit relabeling."""
    extract = CatStateExtractor.extract
    owners = {}
    raw_cnots = []

    def record(extractor, *args, **opts):
        circuit = extract(extractor, *args, **opts)
        for spider, qubits in extractor.tree_to_qubits.items():
            for qubit in qubits:
                if qubit in owners:
                    raise ValueError("Overlapping spider ownership")
                owners[qubit] = spider
        raw_cnots.extend(cnot_pairs(circuit))
        return circuit

    with patch.object(CatStateExtractor, 'extract', record):
        circuit, order = compile_route(**kwargs)
    rename = {}
    for raw, scheduled in zip(raw_cnots, cnot_pairs(circuit), strict=True):
        for q, s in zip(raw, scheduled):
            if rename.setdefault(q, s) != s:
                raise ValueError("Extraction and scheduling disagree on qubit identity")
    if len(set(rename.values())) != len(rename):
        raise ValueError("Trace requires a no-reuse schedule")
    return circuit, order, {s: owners[q] for q, s in rename.items()}


def cnot_pairs(circuit):
    for op in circuit.flattened():
        if op.name == 'CX':
            targets = [t.value for t in op.targets_copy()]
            yield from zip(targets[::2], targets[1::2])


def fault_pairs(circuit, owners, basis, checks, logicals, decoder):
    n = checks.shape[1]
    readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
    full = lut_fault_counts(readout, checks, logicals, decoder, max_faults=2)
    _append_flag_detectors(readout, n)
    labels = []
    occurrences = Counter()
    measured = set()
    for op in readout.flattened():
        if op.name in ('M', 'MX'):
            measured.update(t.value for t in op.targets_copy())
        if op.name not in ('DEPOLARIZE2', 'DEPOLARIZE1', 'X_ERROR', 'Z_ERROR'):
            continue
        width = 2 if op.name == 'DEPOLARIZE2' else 1
        targets = [t.value for t in op.targets_copy()]
        for j in range(0, len(targets), width):
            qs = targets[j:j+width]
            # This diagnostic basis has at most one ancillary qubit per spider.
            wires = [f'{"data" if q<n else "anc"}{owners[q]}' for q in qs]
            gate = {'DEPOLARIZE2': 'CX', 'DEPOLARIZE1': 'prep',
                    'X_ERROR': 'measZ', 'Z_ERROR': 'measX'}[op.name]
            typ = 'one' if width == 1 else ('inside' if owners[qs[0]] == owners[qs[1]] else 'between')
            if op.name == 'DEPOLARIZE1' and qs[0] in measured:
                gate = 'post-measurement'
            name = f'{gate}({",".join(wires)})'
            occurrences[name] += 1
            labels.append((typ, f'{name}#{occurrences[name]}'))
    if len({(q < n, owner) for q, owner in owners.items()}) != len(owners):
        raise ValueError("The stable labels would conflate ancillary qubits")
    _, bad = _lut_masks(checks, logicals, decoder)
    syn_mask = (1 << len(checks))-1
    flag_mask = (1 << readout.num_detectors)-1-syn_mask
    locations = list(zip(labels, location_signatures(readout), strict=True))
    weights = Counter()
    for ((ca, a), (_, masks_a, wa)), ((cb, b), (_, masks_b, wb)) in combinations(locations, 2):
        masks = masks_a[:, None] ^ masks_b
        visible = (masks & syn_mask) | ((masks >> readout.num_detectors) << len(checks))
        failing = ((masks & flag_mask) == 0) & bad[visible]
        weight = round(225 * float(wa @ (failing @ wb)))
        if weight:
            first, second = sorted(((a, ca), (b, cb)))
            weights[(first[0], second[0]), (first[1], second[1])] = weight
    assert full['lut_faults_1'] == 0 and sum(weights.values()) == round(full['lut_faults_2']*225)
    return weights


def masked_flag_witness(circuit, owners, basis, checks, logicals, decoder):
    """Inject X at preparation and Z-basis readout on the ancilla belonging to data 8."""
    n = checks.shape[1]
    ancilla, = [q for q, owner in owners.items() if q >= n and owner == 8]
    readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
    samples = []
    for mask_readout in (False, True):
        sim = stim.FlipSimulator(batch_size=1, disable_stabilizer_randomization=True)
        injected = []
        for op in readout.flattened():
            if op.name not in ('DEPOLARIZE1', 'DEPOLARIZE2', 'X_ERROR', 'Z_ERROR'):
                sim.do(op)
                continue
            if ancilla not in [t.value for t in op.targets_copy()]:
                continue
            preparation = op.name == 'DEPOLARIZE1' and not injected
            readout_flip = op.name == 'X_ERROR' and mask_readout
            if preparation or readout_flip:
                sim.do(stim.Circuit(f'X_ERROR(1) {ancilla}'))
                injected.append(op.name)
        if injected != (['DEPOLARIZE1', 'X_ERROR'] if mask_readout else ['DEPOLARIZE1']):
            raise ValueError('Unexpected ancilla preparation or readout')
        samples.append(sim.get_measurement_flips()[:, 0])
    samples = np.array(samples, dtype=np.uint8)
    errors = samples[:, -n:]
    corrections, valid = decoder.batch_decode_z(errors @ checks.T % 2)
    residual = ((errors ^ corrections) @ logicals.T) % 2
    assert np.count_nonzero(samples[0,:-n]) == 1 and not samples[1,:-n].any()
    return dict(data_flips=list(map(int,np.flatnonzero(errors[1]))), accepted=bool(valid[1]),
                residual_logical=list(map(int,residual[1])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    meta = json.loads(args.snapshot.read_text())
    if (meta['code'],meta['basis'],meta['objective']) != ('9_1_3','Z','logicals'):
        parser.error('Supply the 9_1_3 logical-count Z basis snapshot.')
    basis, _, checks, _, logicals, distance = load_prep_checks(meta['code'], meta['basis'])
    _, compile_route = prepare_cat_routing(np.array(meta['matrix']), distance, basis=basis, analyze_hook_errors=True)
    decoder = LutDecoder(checks)
    tables = {}
    orders = {}
    witnesses = {}
    for label in ('critical_path_first', 'row0_swap', 'active_spider_first'):
        random.seed(meta['seed'])
        if label == 'row0_swap':
            chains = port_chains(orders['critical_path_first'])
            row = chains[0]
            if row[:2] != ((0,2),(0,1)):
                raise ValueError('Unexpected diagnostic basis or starting route.')
            changed = ((row[1], row[0], *row[2:]), *chains[1:])
            order = linearize(changed)
            assert order is not None and port_chains(order) == changed
            circuit, order, owners = labeled_circuit(compile_route, edge_order=order)
        else:
            circuit, order, owners = labeled_circuit(compile_route, heuristic=label)
        witnesses[label] = masked_flag_witness(circuit, owners, basis, checks, logicals, decoder)
        orders[label] = order
        tables[label] = fault_pairs(circuit, owners, basis, checks, logicals, decoder)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'trace-witness.json').write_text(json.dumps(witnesses, indent=2)+'\n')
    (args.output/'trace-orders.json').write_text(json.dumps(orders, indent=2)+'\n')
    with (args.output/'trace-pairs.csv').open('w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(('location_a','location_b','class_a','class_b',*tables))
        for pair, classes in sorted(set().union(*tables.values())):
            wr.writerow((*pair, *classes, *(t[pair,classes]/225 for t in tables.values())))


if __name__ == '__main__':
    main()
