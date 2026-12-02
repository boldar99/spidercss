"""Paired comparison of a fixed suffix-port rule and a move-matched random control."""
import argparse
import csv
import hashlib
import json
import random
from collections import Counter
from pathlib import Path
from statistics import median

import numpy as np
import stim

from spidercss.benchmark import make_benchmark_readout
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import lut_fault_counts, lut_rate_bounds
from spidercss.port_routing import PORT_HEURISTICS, SuffixPortRule
from spidercss.spider_leg_matcher import linearize, port_chains
from spidercss.stochastic_benchmark import _validate_candidate
from spidercss.utils import load_prep_checks


def uniform_row_swaps(start, steps, seed):
    """Use the same number of legal adjacent row exchanges as the proposed rule."""
    rng = random.Random(seed)
    state = port_chains(start)
    rows = len({r for r, _ in start})
    order = start
    for _ in range(steps):
        choices = [(r,j) for r, chain in enumerate(state[:rows]) for j in range(1,len(chain))]
        rng.shuffle(choices)
        for r,j in choices:
            chain = state[r]
            new = (*chain[:j-1], chain[j], chain[j-1], *chain[j+1:])
            proposal = (*state[:r], new, *state[r+1:])
            feasible = linearize(proposal)
            if feasible is not None:
                state, order = proposal, feasible
                break
        else:
            raise RuntimeError('Unable to match the number of legal swaps')
    return order


def write_csv(path, records):
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)


def compare(meta, objectives, case_directory, seeds, output):
    code = meta['code']
    basis, row, checks, _, logicals, d = load_prep_checks(code, meta['basis'])
    weight = (d+1)//2
    matrix = np.array(meta['matrix'], dtype=np.int8)
    decoder = LutDecoder(checks)
    rule = SuffixPortRule(matrix, checks, logicals, decoder, d)
    groups, compile_route = prepare_cat_routing(matrix, d, basis=basis, analyze_hook_errors=True,
                                                is_perfect_code=code=='7_1_3')
    dest = output / code / case_directory
    dest.mkdir(parents=True, exist_ok=True)
    scores, bounds, paired, summaries = {}, {}, [], []

    def measure(circuit, *, bound):
        key = hashlib.sha256(str(circuit).encode()).hexdigest()[:16]
        if key not in scores or (bound and key not in bounds):
            readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
            if key not in scores:
                _validate_candidate(circuit, basis, row)
                counts = lut_fault_counts(readout, checks, logicals, decoder, max_faults=weight)
                scores[key] = dict(score=counts[f'lut_faults_{weight}'], locations=counts['locations'],
                                   failed_lower=any(counts[f'lut_faults_{k}'] for k in range(1,weight)))
            if bound:
                b = lut_rate_bounds(readout, checks, logicals, decoder, projection_bits=16 if code=='49_1_5' else 14)
                bounds[key] = dict(ler_low=b['lut_ler_low'], ler_high=b['lut_ler_high'])
                circuit.to_file(dest/f'{key}.stim')
        return dict(hash=key, **scores[key], **(bounds[key] if bound else {}))

    for heuristic in PORT_HEURISTICS:
        trials = []
        for seed in seeds:
            random.seed(seed)
            np.random.seed(seed)
            original, start = compile_route(heuristic)
            proposed, moves = rule.apply(start)
            control = uniform_row_swaps(start, len(moves), seed)
            row_count = len({r for r, _ in start})
            for order in (proposed,control):
                assert port_chains(order)[row_count:] == port_chains(start)[row_count:]
                assert len(order) == len(groups) and set(order) == groups.keys()
            base = measure(original, bound=True)
            assert not base['failed_lower']
            raw = measure(compile_route(edge_order=proposed)[0], bound=True) if moves else base
            rand = measure(compile_route(edge_order=control)[0], bound=False) if moves else base
            assert base['locations'] == raw['locations'] == rand['locations']
            chosen = raw if not raw['failed_lower'] and raw['score'] < base['score'] else base
            trial = dict(code=code, basis=objectives, prep_basis=basis, case_directory=case_directory,
                         heuristic=heuristic, routing_seed=seed, fault_weight=weight,
                         moves=len(moves), proxy_decrease=sum(gain for _,_,gain in moves),
                         starting_hash=base['hash'], proposed_hash=raw['hash'], random_hash=rand['hash'],
                         checked_hash=chosen['hash'], locations=base['locations'], starting_count=base['score'],
                         proposed_count=raw['score'], random_count=rand['score'],
                         proposed_failed_lower=raw['failed_lower'], random_failed_lower=rand['failed_lower'],
                         checked_count=chosen['score'], starting_ler_low=base['ler_low'], starting_ler_high=base['ler_high'],
                         proposed_ler_low=raw['ler_low'], proposed_ler_high=raw['ler_high'],
                         drop_pct=100*(base['score']-raw['score'])/base['score'],
                         random_drop_pct=100*(base['score']-rand['score'])/base['score'])
            trials.append(trial)
        paired.extend(trials)
        diffs = [r['drop_pct'] for r in trials]
        summaries.append(dict(code=code, basis=objectives, prep_basis=basis, case_directory=case_directory,
                              heuristic=heuristic, seeds=len(trials),
                              distinct_starts=len({r['starting_hash'] for r in trials}),
                              improved=sum(x>0 for x in diffs),tied=diffs.count(0),worse=sum(x<0 for x in diffs),
                              lower_weight_failures=sum(r['proposed_failed_lower'] for r in trials),
                              median_drop_pct=median(diffs),worst_drop_pct=min(diffs),best_drop_pct=max(diffs),
                              random_median_drop_pct=median(r['random_drop_pct'] for r in trials),
                              checked_median_drop_pct=median(max(0,x) if not r['proposed_failed_lower'] else 0
                                                           for x,r in zip(diffs,trials))))
    write_csv(dest/'paired.csv', paired)
    write_csv(dest/'summary.csv', summaries)
    print(code, objectives, [(s['heuristic'],round(s['median_drop_pct'],2),s['improved'],s['worse'])
                             for s in summaries], flush=True)
    return paired, summaries


def refine_close_rates(paired, output):
    """Tighten overlapping finite-noise bounds for accepted leading-count improvements."""
    records = []
    cache = {}
    for r in paired:
        if r['checked_hash'] == r['starting_hash']:
            continue
        if (float(r['proposed_ler_high']) < float(r['starting_ler_low'])
                or float(r['starting_ler_high']) < float(r['proposed_ler_low'])):
            continue
        code = r['code']
        basis, _, checks, _, logicals, _ = load_prep_checks(code, r['prep_basis'])
        decoder = LutDecoder(checks)
        record = {k: r[k] for k in ('code', 'basis', 'prep_basis', 'case_directory', 'heuristic', 'routing_seed')}
        for variant in ('starting', 'proposed'):
            key = r[f'{variant}_hash']
            if key not in cache:
                circuit = stim.Circuit.from_file(output / code / r['case_directory'] / f'{key}.stim')
                readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
                cache[key] = lut_rate_bounds(readout, checks, logicals, decoder, projection_bits=18)
            record[f'{variant}_hash'] = key
            for side in ('low', 'high'):
                record[f'{variant}_ler_{side}'] = cache[key][f'lut_ler_{side}']
        records.append(record)
    path = output/'close-ler.csv'
    with path.open('w', newline='') as f:
        columns = ('code', 'basis', 'prep_basis', 'case_directory', 'heuristic', 'routing_seed', 'starting_hash',
                   'starting_ler_low', 'starting_ler_high', 'proposed_hash', 'proposed_ler_low', 'proposed_ler_high')
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(records)


def flag_readout_breakdown(paired, output):
    """Split the full leading count by whether a fault flips a flag measurement."""
    records = []
    for code, prep_basis in dict.fromkeys((r['code'], r['prep_basis']) for r in paired):
        cases = [r for r in paired if r['code'] == code and r['prep_basis'] == prep_basis]
        basis, _, checks, _, logicals, distance = load_prep_checks(code, prep_basis)
        decoder = LutDecoder(checks)
        weight = (distance+1)//2
        cache = {}
        for r in cases:
            data = {k:r[k] for k in ('code', 'basis', 'prep_basis', 'case_directory', 'heuristic', 'routing_seed')}
            for variant in ('starting','proposed'):
                key = r[f'{variant}_hash']
                if key not in cache:
                    path = output / code / r['case_directory'] / f'{key}.stim'
                    readout = make_benchmark_readout(stim.Circuit.from_file(path), basis, checks, logicals, .001, 0)
                    masked = stim.Circuit()
                    for op in readout:
                        # The benchmark inserts these flips immediately before the flag
                        # measurements. The final data measurement is already noiseless.
                        if op.name not in ('X_ERROR','Z_ERROR'):
                            masked.append(op)
                    cache[key] = lut_fault_counts(masked, checks, logicals, decoder,
                                                  max_faults=weight)[f'lut_faults_{weight}']
                total = float(r[f'{variant}_count'])
                without = cache[key]
                assert without <= total + 1e-10
                data[f'{variant}_without_flag_readout'] = without
                data[f'{variant}_with_flag_readout'] = total - without
            records.append(data)
    write_csv(output/'flag-readout-breakdown.csv', records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--basis-root', type=Path, default=Path('out/stochastic'))
    parser.add_argument('--output', type=Path, default=Path('out/stochastic/fault-aware-ports'))
    parser.add_argument('--codes', nargs='+', default=['7_1_3','9_1_3','17_1_5','25_1_5','49_1_5'])
    parser.add_argument('--seeds', type=int, nargs='+', default=list(range(16)))
    args = parser.parse_args()
    if len(set(args.seeds)) != len(args.seeds) or any(seed < 0 or seed >= 2**32 for seed in args.seeds):
        parser.error('Supply distinct unsigned 32-bit routing seeds.')
    paired, summaries = [], []
    for code in args.codes:
        snapshots = {}
        for path in sorted((args.basis_root/code).glob('*/circuits/*-1000-*/basis.json')):
            meta = json.loads(path.read_text())
            key = meta['basis'], tuple(map(tuple,meta['matrix']))
            snapshots.setdefault(key, []).append(meta)
        if not snapshots:
            parser.error(f'No saved basis found for {code}')
        cases = [(group[0], '+'.join(sorted({m['objective'] for m in group}))) for group in snapshots.values()]
        names = Counter(label for _, label in cases)
        for meta, label in cases:
            directory = label
            if names[label] > 1:
                digest = hashlib.sha256(np.array(meta['matrix'], dtype=np.int8).tobytes()).hexdigest()[:16]
                directory = f"{label}-{meta['basis']}-{digest}"
            rows, stats = compare(meta, label, directory, args.seeds, args.output)
            paired.extend(rows)
            summaries.extend(stats)
    write_csv(args.output/'paired.csv', paired)
    write_csv(args.output/'summary.csv', summaries)
    flag_readout_breakdown(paired, args.output)
    refine_close_rates(paired, args.output)


if __name__ == '__main__':
    main()
