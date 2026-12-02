"""Summarize completed shot records without pooling identical circuit hashes twice."""
import argparse
import csv
import json
from math import hypot
from pathlib import Path

import numpy as np
from scipy.stats import fisher_exact
from matplotlib import pyplot as plt

from experiments.scale_lut import OUTPUT, ROOT, catalog, write_json
from spidercss.results_parser import wilson_score_interval


def save_csv(path, records):
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)


def measured(case, key, root):
    data = json.loads((root/case['code']/'shots'/f'{key}.json').read_text())
    assert (data['code'], data['basis'], data['circuit_hash'], data['p'], data['p_mem'], data['policy']) == (
        case['code'], case['basis'], key, .001, 0, 'lut')
    assert data['cutoff'] == (None if case['distance'] % 2 else (case['distance']-1)//2)
    assert len({batch[4] for batch in data['chunks']}) == len(data['chunks'])
    sums = np.sum([batch[:4] for batch in data['chunks']], axis=0)
    assert tuple(sums) == tuple(data[k] for k in ('shots','flagged','discarded','failures'))
    n = int(data['shots'] - data['flagged'] - data['discarded'])
    failures = data['failures']
    assert 0 < n <= data['shots'] and 0 <= failures <= n
    rate = failures/n
    lo,hi = wilson_score_interval(rate, n)
    return dict(code=case['code'], n=case['n'], distance=case['distance'], logicals=case['monitored_logicals'],
                checks=case['checks'], lut_syndromes=1 << case['checks'], packed_lut_bytes=4 << case['checks'],
                flag_measurements=data['detectors']-case['checks'], basis=case['basis'], hash=key, cx=data['num_cx'],
                physical_qubits=data['physical_qubits'], events=data['dem_events'],
                shots=data['shots'], flagged=data['flagged'], discarded=data['discarded'], accepted=n,
                failures=failures, acceptance=n/data['shots'], per_billion=1e9*rate,
                lo95=1e9*max(0,lo), hi95=1e9*min(1,hi), sampling_seconds=data['sampling_seconds'])


def compare(a,b):
    same = a['hash'] == b['hash']
    delta = b['per_billion'] - a['per_billion']
    lo = delta-hypot(b['per_billion']-b['lo95'],a['hi95']-a['per_billion'])
    hi = delta+hypot(b['hi95']-b['per_billion'],a['per_billion']-a['lo95'])
    p = 1. if same else fisher_exact([[a['failures'], a['accepted']-a['failures']],
                                      [b['failures'], b['accepted']-b['failures']]]).pvalue
    return dict(code=a['code'], family=a['family'], heuristic=a['heuristic'], original_hash=a['hash'],
                checked_hash=b['hash'], same_circuit=same, original_score=a['score'], checked_score=b['score'],
                original_failures=a['failures'], original_accepted=a['accepted'],
                checked_failures=b['failures'], checked_accepted=b['accepted'],
                original_per_billion=a['per_billion'], checked_per_billion=b['per_billion'],
                delta_per_billion=delta, delta_lo95=0 if same else lo, delta_hi95=0 if same else hi, p=p)


def compare_previous(unique, root):
    """Cross-check against previous raw-measurement Monte Carlo with the identical LUT and noise."""
    by_code = {}
    records = []
    for result in unique:
        code, basis, key = result['code'], result['basis'], result['hash']
        if code not in by_code:
            archives = {}
            for path in sorted((ROOT / code / basis / 'p-0.001' / 'ler').glob('*.json')):
                old = json.loads(path.read_text())
                cutoff = (result['distance']-1)//2 if result['distance'] % 2 == 0 else None
                if (old.get('estimate_ler') and old.get('decoding_policy','lut') == 'lut'
                        and (old['p'],old['p_mem'],old['max_decodable_weight']) == (.001,0,cutoff)):
                    archives.setdefault(old['circuit_hash'],(path,old))
            by_code[code] = archives
        if key in by_code[code]:
            path,old = by_code[code][key]
            n = old['num_samples'] - old['total_flagged'] - old['total_discarded']
            k = old['total_incorrect']
            p = fisher_exact([[k,n-k],[result['failures'],result['accepted']-result['failures']]]).pvalue
            records.append(dict(code=code,hash=key,previous_file=str(path),previous_shots=old['num_samples'],
                                previous_accepted=n,previous_failures=k,previous_per_billion=k/n*1e9,
                                new_accepted=result['accepted'],new_failures=result['failures'],
                                new_per_billion=result['per_billion'],p=p))
    if records:
        save_csv(root/'previous-check.csv',records)


def report(root=OUTPUT, shots=500_000_000, selected_codes=None):
    unique, routes, paired, codes = [], [], [], []
    for code in (catalog() if selected_codes is None else selected_codes):
        case = json.loads((root/code/'manifest.json').read_text())
        assert case['encoded_by_ranks'] == case['monitored_logicals'] == int(code.split('_')[1])
        lookup = {key: measured(case,key,root) for key in dict.fromkeys(r['hash'] for r in case['routes'])}
        assert all(r['shots'] == shots for r in lookup.values())
        unique.extend(lookup.values())
        by_name = {}
        for r in case['routes']:
            result = dict(**lookup[r['hash']], family=r['family'], heuristic=r['heuristic'], score=r['score'],
                          basis_and_setup_seconds=r['basis_and_setup_seconds'],
                          compile_and_check_seconds=r['compile_and_check_seconds'])
            routes.append(result)
            by_name[r['family'],r['heuristic']] = result
        for (family,h),result in by_name.items():
            if h.startswith('suffix_'):
                paired.append(compare(by_name[family,h.removeprefix('suffix_')],result))
        active = by_name['cnot','active_spider_first']
        checked = by_name.get(('cnot','suffix_active_spider_first'))
        codes.append(dict(**active, distinct_circuits=len(lookup), config_count=len(by_name), total_shots=shots*len(lookup),
                          checked_active_per_billion=checked['per_billion'] if checked else '',
                          checked_active_hash=checked['hash'] if checked else ''))
    # Holm correction over distinct nonidentical pairs only.
    pvalues = {tuple(sorted((r['original_hash'],r['checked_hash']))):r['p'] for r in paired if not r['same_circuit']}
    adjusted, last = {}, 0.
    for i,(key,p) in enumerate(sorted(pvalues.items(),key=lambda item:item[1])):
        last = max(last,min(1.,p*(len(pvalues)-i)))
        adjusted[key]=last
    for r in paired:
        r['holm_p'] = adjusted.get(tuple(sorted((r['original_hash'],r['checked_hash']))),1.)
    for name,records in [('circuits',unique),('routes',routes),('paired',paired),('codes',codes)]:
        if records:
            save_csv(root/f'{name}.csv',records)
        elif name == 'paired':
            with (root/'paired.csv').open('w') as f:
                f.write('code,family,heuristic,original_hash,checked_hash\n')
    seeds = set()
    for r in unique:
        checkpoint = json.loads((root/r['code']/'shots'/f"{r['hash']}.json").read_text())
        for *_, seed in checkpoint['chunks']:
            if seed in seeds:
                raise ValueError('Monte Carlo chunk seed reused')
            seeds.add(seed)
    metadata = dict(
        selector='n <= 45 or d <= 5' if [r['code'] for r in codes] == catalog() else 'explicit code list',
        code_ids=[r['code'] for r in codes], shots_per_distinct_circuit=shots, operation_error_rate=.001,
        idle_error_rate=0, decoding='minimum-weight LUT, floor((d-1)/2) cutoff for even d',
        failure='at least one residual logical bit on an accepted block',
        sampler='exact Stim detector error model, independent seeded chunks', stim_version=checkpoint['stim_version'],
        codes=len(codes), route_labels=len(routes), distinct_circuits=len(unique), total_shots=sum(r['shots'] for r in unique),
        total_accepted=sum(r['accepted'] for r in unique), total_failures=sum(r['failures'] for r in unique),
        unique_changed_pairs=len(pvalues), independent_chunks=len(seeds),
        max_physical_qubits=max(r['physical_qubits'] for r in unique), max_cx=max(r['cx'] for r in unique),
        max_lut_syndromes=max(r['lut_syndromes'] for r in unique),
        sampling_seconds_range=[min(r['sampling_seconds'] for r in unique),max(r['sampling_seconds'] for r in unique)],
        asset_corrections='boldar99/hyper-packed-se@f679e3b91910eeb06391063963f1e644ec806a20, 24_4_5 L_x and 41_1_9 H_z',
        rate_intervals='95% Wilson, per billion accepted', difference_intervals='95% Newcombe, checked minus original',
        paired_testing='two-sided Fisher exact; Holm over unique changed pairs',
    )
    write_json(root/'run.json',metadata)
    compare_previous(unique,root)
    fig,ax=plt.subplots(figsize=(8,4.8),layout='constrained')
    for d in sorted({r['distance'] for r in unique}):
        pts=[r for r in unique if r['distance']==d]
        ax.scatter([r['physical_qubits'] for r in pts],[r['sampling_seconds'] for r in pts],
                   label=f'd = {d}',s=25,alpha=.75)
    ax.set(xlabel='Physical circuit qubits, including ancillas',ylabel=f'Sampling time for {shots:,} shots (seconds)',
           title='Measured simulation cost per distinct circuit',xscale='log',yscale='log')
    ax.set_xticks([5, 10, 20, 40, 80, 160, 280], labels=['5','10','20','40','80','160','280'])
    ax.set_yticks([5, 10, 20, 40, 80], labels=['5','10','20','40','80'])
    ax.grid(alpha=.2,which='both')
    ax.legend(ncol=2,frameon=False)
    fig.savefig(root/'scaling.png',dpi=180)
    plt.close(fig)
    print(len(codes),'codes,',len(routes),'route labels,',len(unique),'distinct circuits,',sum(r['shots'] for r in unique),'shots')


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=OUTPUT)
    parser.add_argument('--shots', type=int, default=500_000_000)
    parser.add_argument('--codes', nargs='+', default=catalog())
    args = parser.parse_args()
    report(args.root, args.shots, args.codes)
