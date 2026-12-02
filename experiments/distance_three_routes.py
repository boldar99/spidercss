"""Enumerate port assignments reachable by edge order on a fixed distance-three basis.

With fixed spider shapes and zero idle noise, disjoint edges use disjoint port
pools. Swapping adjacent disjoint edges leaves every local port assignment
unchanged. We visit one word in each such commutation class and discard
orders incompatible with the composite spider groups.
"""
import argparse
import csv
import gzip
import hashlib
import itertools
import json
import math
import multiprocessing as mp
import os
import tempfile
import time
from functools import lru_cache
from pathlib import Path

import numpy as np
import stim

from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.cat_at_origin import CompositeOrderError, cat_at_origin
from spidercss.hook_errors import characterize_stabilizer_splits
from spidercss.lut_decoder import LutDecoder
from spidercss.rank_routes import score_readout
from spidercss.stochastic_benchmark import _validate_candidate
from spidercss.utils import find_pivots_in_matrix, get_conj_M, load_prep_checks


def canonical_orders(edges):
    # Sleep sets suppress words already visited with independent events swapped.
    independent = [sum(1 << j for j, f in enumerate(edges) if e[0] != f[0] and e[1] != f[1]) for e in edges]
    word = []
    def visit(remaining, sleep):
        if not remaining:
            yield tuple(word)
            return
        awake = remaining & ~sleep
        while awake:
            bit = awake & -awake
            awake ^= bit
            i = bit.bit_length() - 1
            word.append(i)
            yield from visit(remaining ^ bit, sleep & independent[i])
            word.pop()
            sleep |= bit
    yield from visit((1 << len(edges)) - 1, 0)


def setup(path, p):
    global meta, matrix, row, checks, logical, decoder, hooks, edges, operation_error
    operation_error = p
    meta = json.loads(Path(path).read_text())
    matrix = np.array(meta['matrix'], dtype=np.int8)
    _, row, checks, _, logical, distance = load_prep_checks(meta['code'], meta['basis'])
    if distance != 3:
        raise ValueError("This experiment enumerates distance-three routes.")
    decoder = LutDecoder(checks)
    hooks = characterize_stabilizer_splits(get_conj_M(matrix))
    pivots, _ = find_pivots_in_matrix(matrix)
    nonpivots = [i for i in range(matrix.shape[1]) if i not in pivots.values()]
    edges = [tuple(map(int, pair)) for pair in zip(*np.nonzero(matrix[:,nonpivots]))]
    score.cache_clear()
    labels.cache_clear()


@lru_cache(None)
def labels(n_det):
    n_bits = n_det + len(logical)
    if n_bits > 16:
        raise ValueError(f"The exact readout table needs 2**{n_bits} states. This runner supports up to 16 bits.")
    ids = np.arange(1 << n_bits)
    synd = len(checks)
    bits = ((ids[:, None] >> np.arange(synd)) & 1).astype(np.uint8)
    corr, valid = decoder.batch_decode_z(bits)
    logs = ids >> n_det
    decoded = ((corr.astype(np.uint8) @ logical.T) % 2) @ (1 << np.arange(len(logical)))
    det = ids & ((1 << n_det) - 1)
    lut = valid & (det >> synd == 0)
    post = det == 0
    return ids, lut, post, lut & (decoded != logs), post & (logs != 0)


def extract(order):
    return cat_at_origin(matrix, 3, basis=meta['basis'], analyze_hook_errors=True,
                         _hook_results=hooks, is_perfect_code=meta['code'] == '7_1_3',
                         edge_order=[edges[i] for i in order])


@lru_cache(2048)
def score(circuit_text):
    circuit = stim.Circuit(circuit_text)
    _validate_candidate(circuit, meta['basis'], row)
    readout = make_benchmark_readout(circuit, meta['basis'], checks, logical, operation_error, 0)
    h = hashlib.sha256(str(readout).encode()).hexdigest()[:16]
    # High-rate depolarization can lack an independent-mechanism Stim DEM.
    if operation_error > .75:
        m = score_readout(readout, checks, logical, decoder)
        return h, m['lut_ler'], m['postselect_ler'], m['lut_acceptance'], m['postselect_acceptance']
    _append_flag_detectors(readout, checks.shape[1])
    ids, lut, post, lut_bad, post_bad = labels(readout.num_detectors)
    prob = np.zeros(len(ids))
    prob[0] = 1
    for event in readout.detector_error_model(approximate_disjoint_errors=False).flattened():
        if event.type != "error":
            continue
        mask = 0
        for target in event.targets_copy():
            if target.is_relative_detector_id():
                mask ^= 1 << target.val
            elif target.is_logical_observable_id():
                mask ^= 1 << (readout.num_detectors + target.val)
            else:
                raise ValueError(target)
        q, = event.args_copy()
        prob = (1-q)*prob + q*prob[ids ^ mask]
    a, b = prob[lut].sum(), prob[post].sum()
    return h, prob[lut_bad].sum()/a, prob[post_bad].sum()/b, a, b


def evaluate(chunk):
    result = []
    for order in chunk:
        try:
            circuit = extract(order)
        except CompositeOrderError:
            continue
        result.append((order, *score(str(circuit))))
    return result


def chunks(it, n):
    while chunk := list(itertools.islice(it, n)):
        yield chunk


def encode_order(order):
    return '.'.join(map(str, order))


def run(snapshot, out, workers, p):
    setup(snapshot, p)
    snapshot_hash = hashlib.sha256(matrix.tobytes()).hexdigest()[:16]
    dest = out / meta['code'] / meta['basis'] / snapshot.parent.name / f"{snapshot_hash}-p-{p}"
    dest.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    best = [None, None]
    n = 0
    orders = canonical_orders(edges)
    with tempfile.NamedTemporaryFile(dir=dest, suffix='.csv.gz', delete=False) as temp:
        part = Path(temp.name)
    with mp.get_context('fork').Pool(workers) as pool, gzip.open(part, 'wt', newline='', compresslevel=1) as f:
        writer = csv.writer(f)
        writer.writerow(['edge_order','circuit_hash','lut_ler','postselect_ler','lut_acceptance','postselect_acceptance'])
        for batch in pool.imap(evaluate, chunks(orders, 64)):
            for order,h,lut,post,a,b in batch:
                writer.writerow([encode_order(order), h, lut, post, a, b])
                n += 1
                for i,rate in enumerate([lut,post]):
                    if best[i] is None or rate < best[i][0] and not math.isclose(rate, best[i][0], rel_tol=1e-12):
                        best[i] = rate, order, h
            if batch and n % 4096 == 0:
                print(meta['code'],meta['objective'],n,round(time.monotonic()-start,1),flush=True)
    os.replace(part, dest / 'orders.csv.gz')
    record = dict(code=meta['code'], basis=meta['basis'], objective=meta['objective'], orders=n,
                  edges=edges, basis_seed=meta['seed'], p=p, p_mem=0)
    for i,policy in enumerate(['lut','postselect']):
        rate, order, h = best[i]
        circ = extract(order)
        readout = make_benchmark_readout(circ,meta['basis'],checks,logical,p,0)
        metrics = score_readout(readout,checks,logical,decoder)
        assert math.isclose(rate, metrics[policy+'_ler'], rel_tol=1e-10)
        record[policy] = dict(edge_order=[edges[j] for j in order], circuit_hash=h, **metrics)
        circ.to_file(dest/f'best-{policy}.stim')
    (dest/'summary.json').write_text(json.dumps(record,indent=2)+'\n')
    print('finished',meta['code'],meta['objective'],n,round(time.monotonic()-start,1),best, flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshots',nargs='+',type=Path)
    parser.add_argument('--workers',type=int,default=6)
    parser.add_argument('--p',type=float,default=.001)
    parser.add_argument('--output',type=Path,default=Path('out/route-enumeration'))
    args=parser.parse_args()
    if args.workers < 1 or not 0 < args.p < 1:
        parser.error("Use a positive worker count and 0 < p < 1.")
    for path in args.snapshots:
        run(path,args.output,args.workers,args.p)
