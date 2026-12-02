"""Simulate every distinct compiled readout in the catalog sweep with Stim's exact DEM sampler."""
import argparse
import hashlib
import fcntl
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path
from time import perf_counter

import numpy as np
import stim
from numba import njit

from experiments.scale_lut import OUTPUT, catalog, write_json
from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.utils import load_prep_checks


@njit(cache=True)
def build_logical_lut(check_columns, logical_columns, m, max_weight):
    """Same ascending-qubit BFS and tie-break as LutDecoder, storing only the logical correction."""
    size = 1 << m
    correction = np.full(size, -1, np.int32)
    queue = np.empty(size, np.int32)
    queue[0] = 0
    correction[0] = 0
    start, stop = 0, 1
    for depth in range(max_weight):
        tail = stop
        for j in range(start, stop):
            syndrome = queue[j]
            for q in range(len(check_columns)):
                nxt = syndrome ^ check_columns[q]
                if correction[nxt] < 0:
                    correction[nxt] = correction[syndrome] ^ logical_columns[q]
                    queue[tail] = nxt
                    tail += 1
        if tail == stop or tail == size:
            break
        start, stop = stop, tail
    return correction


def pack_columns(matrix):
    return np.asarray((1 << np.arange(len(matrix))) @ matrix, dtype=np.int32)


@lru_cache(maxsize=2)
def decoder_for_code(code, basis):
    _, _, checks, _, logicals, d = load_prep_checks(code, basis)
    cutoff = checks.shape[1] if d % 2 else (d - 1)//2
    return build_logical_lut(pack_columns(checks), pack_columns(logicals), len(checks), cutoff)


@njit(cache=True)
def decode_batch(detectors, observables, m, lut):
    """Detectors are the final syndrome followed by herald flags. Bits are little endian."""
    flagged = discarded = failures = 0
    syndrome_bytes = (m + 7)//8
    flag_start_byte = m//8
    first_flag_mask = 255 ^ ((1 << (m % 8)) - 1)
    for i in range(len(detectors)):
        has_flag = False
        if flag_start_byte < detectors.shape[1]:
            has_flag = bool(detectors[i, flag_start_byte] & first_flag_mask)
        for j in range(flag_start_byte + 1, detectors.shape[1]):
            if has_flag:
                break
            has_flag = bool(detectors[i, j])
        if has_flag:
            flagged += 1
            continue
        syndrome = 0
        for j in range(syndrome_bytes):
            syndrome |= int(detectors[i, j]) << (8*j)
        correction = lut[syndrome & ((1 << m)-1)]
        if correction < 0:
            discarded += 1
            continue
        logical = 0
        for j in range(observables.shape[1]):
            logical |= int(observables[i, j]) << (8*j)
        failures += logical != correction
    return flagged, discarded, failures


def simulate(job):
    root, code, key, basis, shots, chunk_size = job
    dest = root/code
    path = dest/'shots'/f'{key}.json'
    path.parent.mkdir(exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return simulate_locked(dest, path, code, key, basis, shots, chunk_size)


def simulate_locked(dest, path, code, key, basis, shots, chunk_size):
    circuit = stim.Circuit.from_file(dest/'circuits'/f'{key}.stim')
    _, _, checks, _, logicals, d = load_prep_checks(code, basis)
    readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)
    if hashlib.sha256(str(readout).encode()).hexdigest()[:16] != key:
        raise ValueError(f'Circuit/readout hash mismatch for {code} {key}')
    _append_flag_detectors(readout, checks.shape[1])
    dem = readout.detector_error_model(approximate_disjoint_errors=False)
    lut = decoder_for_code(code, basis)
    config = dict(code=code, circuit_hash=key, basis=basis, p=.001, p_mem=0,
                  policy='lut', cutoff=None if d%2 else (d-1)//2, stim_version=stim.__version__,
                  decoder_version=1, detectors=dem.num_detectors, dem_events=dem.num_errors,
                  num_cx=sum(len(op.targets_copy())//2 for op in circuit if op.name=='CX'),
                  physical_qubits=circuit.num_qubits)
    if path.exists():
        result = json.loads(path.read_text())
        if any(result[k] != v for k,v in config.items()):
            raise ValueError(f'Incompatible checkpoint {path}')
    else:
        result = dict(**config, shots=0, flagged=0, discarded=0, failures=0, sampling_seconds=0., chunks=[])
    while result['shots'] < shots:
        count = min(chunk_size, shots-result['shots'])
        label = f"scale-lut-v1/{code}/{key}/{result['shots']}"
        seed = int.from_bytes(hashlib.sha256(label.encode()).digest()[:8],'little')
        sampler = dem.compile_sampler(seed=seed)
        then = perf_counter()
        totals = np.zeros(3, dtype=np.int64)
        batch = 131072
        for offset in range(0, count, batch):
            det, obs, _ = sampler.sample(min(batch, count-offset), bit_packed=True)
            totals += decode_batch(det, obs, len(checks), lut)
        f, dsc, fail = map(int, totals)
        assert 0 <= fail <= count-f-dsc
        result['chunks'].append([count, f, dsc, fail, seed])
        result['shots'] += count
        result['flagged'] += f
        result['discarded'] += dsc
        result['failures'] += fail
        result['sampling_seconds'] += perf_counter()-then
        write_json(path,result)
    return code,key,result['failures']


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codes',nargs='+',default=catalog())
    parser.add_argument('--root',type=Path,default=OUTPUT)
    parser.add_argument('--shots',type=int,default=500_000_000)
    parser.add_argument('--workers',type=int,default=7)
    parser.add_argument('--chunk-size',type=int,default=25_000_000)
    args=parser.parse_args()
    if min(args.shots,args.workers,args.chunk_size)<=0:
        parser.error('Shots, workers, and chunk size must be positive.')
    jobs=[]
    for code in args.codes:
        if (args.root / code / 'generation-error.txt').exists():
            raise ValueError(f'{code} has a generation error. Regenerate it before sampling.')
        manifest=json.loads((args.root/code/'manifest.json').read_text())
        for key in dict.fromkeys(r['hash'] for r in manifest['routes']):
            jobs.append((args.root,code,key,manifest['basis'],args.shots,args.chunk_size))
    # Start some of the largest tasks early to avoid a long single-job tail.
    jobs.sort(key=lambda job:-int(job[1].split('_')[0]))
    print('START',len(jobs),'distinct circuits;',args.shots,'shots each',flush=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures=[pool.submit(simulate,job) for job in jobs]
        for i,future in enumerate(as_completed(futures),1):
            print('DONE',i,len(jobs),*future.result(),flush=True)


if __name__=='__main__':
    main()
