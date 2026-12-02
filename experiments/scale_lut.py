"""Generate the catalog circuits for the no-idle LUT scaling benchmark."""
import argparse
import hashlib
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from time import perf_counter

import galois
import numpy as np

from spidercss.benchmark import CP_SAT_SEED_MODULUS, make_benchmark_readout
from spidercss.cat_at_origin import prepare_cat_routing
from spidercss.lut_decoder import LutDecoder
from spidercss.optimize_parity_matrix import row_optimize_matrix
from spidercss.port_routing import PORT_HEURISTICS, SuffixPortRule, physical_score
from spidercss.stochastic_benchmark import _validate_candidate
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, get_project_root, load_prep_checks


ROOT = Path('out/stochastic')
OUTPUT = ROOT / 'catalog-lut-scale'


def catalog():
    entries = {}
    for path in (get_project_root()/'assets/qeccs').glob('*/*.json'):
        entry = json.loads(path.read_text())
        if entry['n'] <= 45 or entry['d'] <= 5:
            entries[path.stem] = (entry['n'], entry['d'])
    return sorted(entries, key=lambda code: (*entries[code], code))


def write_json(path, record):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, indent=2)+'\n')
    os.replace(tmp, path)


def prepare(code, output):
    destination = output / code
    destination.mkdir(parents=True, exist_ok=True)
    basis, rows, checks, row_logicals, logicals, d = load_prep_checks(code)
    seed = int(hashlib.sha256(code.encode()).hexdigest()[:8], 16) % CP_SAT_SEED_MODULUS
    gf = galois.GF(2)
    n = rows.shape[1]
    k_rank = n - np.linalg.matrix_rank(gf(rows)) - np.linalg.matrix_rank(gf(checks))
    assert not ((rows @ checks.T) % 2).any() and not ((rows @ logicals.T) % 2).any()
    assert np.linalg.matrix_rank(gf(np.vstack((checks, logicals)))) - np.linalg.matrix_rank(gf(checks)) == len(logicals)
    if k_rank != len(logicals) or np.linalg.matrix_rank(gf((row_logicals @ logicals.T) % 2)) != k_rank:
        raise ValueError(f'Stabilizer rank and logical operators disagree on {code}')
    record = dict(code=code, basis=basis, n=n, distance=d, encoded_by_ranks=int(k_rank),
                  monitored_logicals=len(logicals), checks=len(checks), seed=seed, tries=1000,
                  routes=[])
    save = destination/'circuits'
    save.mkdir(exist_ok=True)
    suffix_supported = d in (3,5)
    decoder = LutDecoder(checks) if suffix_supported else None
    for family in (('cnot','logicals') if suffix_supported else ('cnot',)):
        existing = ROOT/code/basis/'circuits'/f'{family}-1000-{seed}'/'basis.json'
        basis_path = destination/f'{family}-basis.json'
        begin = perf_counter()
        if existing.exists() or basis_path.exists():
            snapshot = json.loads((existing if existing.exists() else basis_path).read_text())
            matrix = np.array(snapshot['matrix'],dtype=np.int8)
        else:
            opts = dict(H_dual=checks,L_row=row_logicals,L_col=logicals) if family == 'logicals' else {}
            score,matrix = row_optimize_matrix(rows,(d-1)//2,1000,rng=np.random.RandomState(seed),**opts)
            snapshot = dict(code=code,basis=basis,objective=family,score=float(score),seed=seed,tries=1000,
                            matrix=matrix.tolist())
        write_json(basis_path,snapshot)
        groups, compile_route = prepare_cat_routing(matrix,d,basis=basis,analyze_hook_errors=True,
                                                    is_perfect_code=code in ('7_1_3','23_1_7'))
        rule = SuffixPortRule(matrix,checks,logicals,decoder,d) if suffix_supported else None
        setup = perf_counter()-begin
        for heuristic in BENCHMARK_ROUTING_HEURISTICS:
            random.seed(seed)
            np.random.seed(seed)
            begin=perf_counter()
            original,order=compile_route(heuristic)
            named=[(heuristic,original,None)]
            if rule is not None and heuristic in PORT_HEURISTICS:
                before=physical_score(original,basis,checks,logicals,decoder,d)
                proposed,moves=rule.apply(order)
                checked=original
                after=before
                if moves:
                    candidate,_=compile_route(edge_order=proposed)
                    candidate_score=physical_score(candidate,basis,checks,logicals,decoder,d)
                    if candidate_score<before:
                        checked,after=candidate,candidate_score
                if not np.isfinite(after):
                    raise ValueError(f'No feasible checked route for {code}/{family}/{heuristic}')
                named=[(heuristic,original,before),('suffix_'+heuristic,checked,after)]
            elapsed=perf_counter()-begin
            for name,circuit,score in named:
                _validate_candidate(circuit,basis,rows)
                readout=make_benchmark_readout(circuit,basis,checks,logicals,.001,0)
                key=hashlib.sha256(str(readout).encode()).hexdigest()[:16]
                circuit.to_file(save/f'{key}.stim')
                record['routes'].append(dict(family=family,heuristic=name,hash=key,score=score,
                                             compile_and_check_seconds=elapsed,basis_and_setup_seconds=setup))
    write_json(destination/'manifest.json',record)
    (destination/'generation-error.txt').unlink(missing_ok=True)
    print('PREPARED',code,len(record['routes']),len({r['hash'] for r in record['routes']}),flush=True)


def attempt(code, output):
    try:
        prepare(code, output)
        return True
    except Exception as exc:
        import traceback
        print('PREPERROR',code,repr(exc),flush=True)
        (output/code/'generation-error.txt').write_text(traceback.format_exc())
        return False


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codes',nargs='+',default=catalog())
    parser.add_argument('--workers',type=int,default=3)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args=parser.parse_args()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        successful = list(pool.map(partial(attempt, output=args.output), dict.fromkeys(args.codes)))
    if not all(successful):
        raise SystemExit('Some circuits could not be generated. See the per-code generation-error.txt files.')


if __name__=='__main__':
    main()
