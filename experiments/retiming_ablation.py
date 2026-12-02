"""Compare per-wire-order-preserving SpiderCSS retimings with the five original routes.

Run from the repository root with python -m experiments.retiming_ablation.
"""
import argparse
import csv
from functools import lru_cache
import hashlib
import heapq
from itertools import islice
import json
import math
from pathlib import Path
from statistics import NormalDist
from tempfile import NamedTemporaryFile

import numpy as np
import stim

from experiments.distance_nine_ft import DataErrors, check_sector, digest, signature_groups, starts
from experiments.scale_lut import write_json
from experiments.scale_lut_shots import decoder_for_code
from spidercss.benchmark import make_benchmark_readout
from spidercss.lut_route_scoring import _dem_events, _flag_order
from spidercss.stochastic_scheduling import RETIMINGS, retime
from spidercss.utils import load_prep_checks

CODES = ('7_1_3', '9_1_3', '17_1_5', '25_1_5', '49_1_5', '20_2_6', '23_1_7',
         '31_1_7', '41_1_9', '42_2_9', '49_1_9', '81_1_9')
OUT = Path('out/stochastic/no-cnot-swaps')
STUDY = Path('out/stochastic/native-pivot-retiming')


def on_wire(circuit):
    """Fingerprint each wire's actual noisy operations, including each CNOT partner."""
    wires = [[] for _ in range(circuit.num_qubits)]
    for op in circuit.flattened():
        if op.name in ('DETECTOR', 'OBSERVABLE_INCLUDE', 'TICK'):
            continue
        targets = tuple(t.value for t in op.targets_copy())
        step = 2 if stim.gate_data(op.name).is_two_qubit_gate else 1
        args = tuple(op.gate_args_copy())
        for i in range(0, len(targets), step):
            operands = targets[i:i + step]
            for wire in operands:
                wires[wire].append((op.name, args, operands))
    return wires


class GraphLut:
    """Exact minimum-weight logical correction for graphlike checks.

    The repository LUT visits data qubits in ascending order. Among equal weights
    this picks the lexicographically first support. Give each edge a smaller
    distinct power-of-two bonus for later qubits to reproduce that tie break.
    """
    def __init__(self, checks, logicals):
        m, n = checks.shape
        adjacency = [[] for _ in range(m + 1)]
        for q in range(n):
            vertices = list(np.flatnonzero(checks[:, q]))
            if len(vertices) == 1:
                vertices.append(m)
            if len(vertices) != 2:
                raise ValueError('Expected one or two syndrome endpoints per data qubit.')
            a, b = map(int, vertices)
            weight = (1 << n) - (1 << (n - q - 1))
            logical = sum(int(x) << i for i, x in enumerate(logicals[:, q]))
            adjacency[a].append((b, weight, logical))
            adjacency[b].append((a, weight, logical))
        costs = []
        for a in range(m + 1):
            best = {a: (0, 0)}
            queue = [(0, a, 0)]
            while queue:
                cost, v, parity = heapq.heappop(queue)
                if cost != best[v][0]:
                    continue
                for w, delta, flip in adjacency[v]:
                    proposed = cost + delta
                    if w not in best or proposed < best[w][0]:
                        best[w] = proposed, parity ^ flip
                        heapq.heappush(queue, (proposed, w, parity ^ flip))
            costs.append([best[w] for w in range(m + 1)])
        self.costs = costs
        self.boundary = 1 << m
        self.solve = lru_cache(maxsize=750_000)(self._solve)
        self.short_data = None
        self.short_keys = None

    def _solve(self, defects):
        if not defects:
            return 0, 0
        a = defects & -defects
        rest = defects ^ a
        others = rest
        best = None
        links = self.costs[a.bit_length() - 1]
        while others:
            b = others & -others
            cost, logical = self.solve(rest ^ b)
            extra, flip = links[b.bit_length() - 1]
            if best is None or cost + extra < best[0]:
                best = cost + extra, logical ^ flip
            others ^= b
        return best

    def batch(self, syndromes):
        def correct(s):
            s = int(s)
            return self.solve(s ^ self.boundary if s.bit_count() % 2 else s)[1]
        if self.short_data is None:
            return np.fromiter(map(correct, syndromes), np.int32, len(syndromes))
        # Distance nine gives a unique logical class through weight four.
        # At weight five, the first ascending qubit that leaves a weight-four
        # completion belongs to the lexicographically first minimum support.
        data = self.short_data
        bits = data.nlogicals
        mask = self.boundary - 1
        if self.short_keys is None:
            ball = data.ball(4)
            keys = np.fromiter((((v & mask) << bits) | (v >> data.nchecks) for v in ball), np.uint64, len(ball))
            keys.sort()
            if np.any((keys[1:] >> bits) == (keys[:-1] >> bits)):
                raise ValueError('Multiple logical classes inside the four-fault data ball.')
            self.short_keys = keys
        keys = self.short_keys
        result = np.empty(len(syndromes), np.int32)
        remaining = np.arange(len(syndromes))
        for column in (0, *data.by_qubit):
            target = syndromes[remaining] ^ (column & mask)
            index = np.minimum(np.searchsorted(keys, target << bits), len(keys)-1)
            found = (keys[index] >> bits) == target
            result[remaining[found]] = (keys[index[found]] & ((1 << bits)-1)) ^ (column >> data.nchecks)
            remaining = remaining[~found]
            if not len(remaining):
                break
        result[remaining] = np.fromiter(map(correct, syndromes[remaining]), np.int32, len(remaining))
        return result


def bits(mask):
    while mask:
        bit = mask & -mask
        yield bit
        mask ^= bit


def grouped_states(readout, n, shots, seed):
    """Exact independent-shot Monte Carlo grouped by identical partial detector states."""
    flagged, unflagged, _ = _dem_events(readout, n)
    width = readout.num_detectors + readout.num_observables
    slots = {}
    free = []
    next_slot = width
    events = []
    for flags, output, p, retired in _flag_order(flagged):
        end = 0
        for b in bits(flags):
            if b not in slots:
                if free:
                    slots[b] = free.pop()
                else:
                    slots[b] = next_slot
                    next_slot += 1
            output |= 1 << slots[b]
        for b in bits(retired):
            i = slots.pop(b)
            end |= 1 << i
            free.append(i)
        events.append((output, p, end))
    assert not slots and 0 < shots <= 2**53
    rng = np.random.Generator(np.random.PCG64DXSM(seed))
    states = np.zeros(1, dtype=object if next_slot > 64 else np.uint64)
    counts = np.array([shots], np.int64)
    for index, (mask, p, retired) in enumerate(events + [(x, p, 0) for x, p in unflagged]):
        if index == len(events):
            states = states.astype(np.uint64)
        if states.dtype == np.uint64:
            mask = np.uint64(mask)
            retired = np.uint64(retired)
        moves = rng.binomial(counts, p)
        counts -= moves
        active = moves > 0
        new = states[active] ^ mask
        added = moves[active]
        if retired:
            keep = (new & retired) == 0
            new, added = new[keep], added[keep]
            keep = (states & retired) == 0
            states, counts = states[keep], counts[keep]
        if len(new):
            indices = np.searchsorted(states, new)
            matched = np.zeros(len(new), dtype=bool)
            valid = indices < len(states)
            matched[valid] = states[indices[valid]] == new[valid]
            counts[indices[matched]] += added[matched]
            states = np.concatenate((states, new[~matched]))
            counts = np.concatenate((counts, added[~matched]))
            order = np.argsort(states, kind='stable')
            states, counts = states[order], counts[order]
        keep = counts > 0
        states, counts = states[keep], counts[keep]
    return states.astype(np.uint64), counts


class Trial:
    def __init__(self, code):
        self.code = code
        self.b, hc, self.h, _, self.l, self.d = load_prep_checks(code)
        self.n = self.h.shape[1]
        self.folder = OUT / code
        self.folder.mkdir(exist_ok=True, parents=True)
        blank = np.empty((0, self.n), dtype=np.uint8)
        self.sectors = [(self.b, self.h, self.l, DataErrors(self.h, self.l)),
                        ('X' if self.b == 'Z' else 'Z', hc, blank, DataErrors(hc, blank))]
        self.decoder = (GraphLut(self.h, self.l) if len(self.h) > 25
                        else decoder_for_code(code, self.b))
        if isinstance(self.decoder, GraphLut) and self.d == 9:
            self.decoder.short_data = self.sectors[0][-1]
        self.verified = {}

    def readout(self, c, idle):
        return make_benchmark_readout(c, self.b, self.h, self.l, .001, idle)

    def safe(self, c, idle):
        key = digest(c), idle
        if key not in self.verified:
            for b, h, l, table in self.sectors:
                groups, _ = signature_groups(c, b, h, l, idle)
                if check_sector(groups, table, self.d, max_faults=self.d // 2) is not None:
                    self.verified[key] = False
                    break
            else:
                self.verified[key] = True
        return self.verified[key]

    def measure(self, c, idle, stage, shots):
        ro = self.readout(c, idle)
        key = digest(ro)
        path = self.folder / f'{key}-{stage}-{shots}.json'
        if path.exists():
            return json.loads(path.read_text())
        seed = int.from_bytes(hashlib.sha256(f'retiming-ablation-v1/{key}/{stage}/{shots}'.encode()).digest()[:16], 'little')
        states, counts = grouped_states(ro, self.n, shots, seed)
        m = len(self.h)
        syn = states & ((1 << m) - 1)
        correction = self.decoder.batch(syn) if isinstance(self.decoder, GraphLut) else self.decoder[syn]
        good = correction >= 0
        accepted = int(counts[good].sum())
        failures = int(counts[good & (correction != states >> m)].sum())
        r = dict(readout=key, shots=shots, accepted=accepted, failures=failures, discarded=int(counts[~good].sum()),
                 flagged=shots-int(counts.sum()), per_billion=1e9*failures/accepted, seed=seed)
        # Different finalists can share the same noisy readout and seed.
        with NamedTemporaryFile('w', dir=path.parent, delete=False) as handle:
            json.dump(r, handle)
            handle.write('\n')
        Path(handle.name).replace(path)
        return r

    def run(self, screen, holdout):
        parents = []
        trials = []
        pool = {}
        for route, source, c in starts(self.code):
            ro = self.readout(c, 0)
            base_wires = on_wire(ro)
            for policy in ('original', *RETIMINGS):
                other = c if policy == 'original' else retime(c, self.n, policy)
                identity = digest(other)
                assert on_wire(self.readout(other, 0)) == base_wires
                pool[identity] = other
                rec = dict(route=route, source=source, policy=policy, circuit=identity, parent=digest(c))
                if not self.safe(other, .00001):
                    raise ValueError(f'Original-wire-order circuit failed FT: {rec}')
                if policy == 'original':
                    parents.append(rec)
                trials.append(dict(**rec, screen=self.measure(other, .00001, 'screen', screen)))
        assert len(parents) == 5
        winner = min(trials, key=lambda x:x['screen']['per_billion'])
        rows = [dict(**r, result=self.measure(pool[r['circuit']], .00001, 'holdout', holdout)) for r in parents+[winner]]
        pool[winner['circuit']].to_file(self.folder/'retiming.stim')
        result = dict(code=self.code, gate_only_change=0, trials=trials, holdout=rows)
        write_json(self.folder/'retiming.json', result)
        print(self.code, 'retiming', winner['route'], winner['policy'], comparison(rows), flush=True)
        return result

    def basis_run(self, screen, holdout):
        """Add the original native and pivot-basis routes, excluding swapped incumbents."""
        index = STUDY / 'basis' / self.code / 'index.csv'
        with index.open() as handle:
            archived = list(csv.DictReader(handle))
        inputs = []
        for r in archived:
            if r['group'] == 'deposited' or r['group'].startswith(('native-', 'pivot-')):
                c = stim.Circuit.from_file(r['path'])
                assert digest(c) == r['hash']
                inputs.append((r, c))
        bases = [(r,c) for r,c in inputs if r['group']=='deposited']
        assert len(bases) == 5
        report = {}
        for label, idle in [('gate_only', 0), ('memory', .00001)]:
            pool = {}
            screened = []
            for r, c in inputs:
                original_wires = on_wire(self.readout(c, 0))
                policies = ('original', *RETIMINGS) if idle else ('original',)
                for policy in policies:
                    other = c if policy == 'original' else retime(c, self.n, policy)
                    key = digest(other)
                    if key in pool:
                        continue
                    if policy != 'original':
                        assert on_wire(self.readout(other, 0)) == original_wires
                    pool[key] = other
                    screened.append(dict(route=r['route'], group=r['group'], policy=policy,
                                         circuit=key, parent=r['hash'],
                                         screen=self.measure(other,idle,'screen',screen)))
            ranked = sorted(screened, key=lambda r:r['screen']['per_billion'])
            if not idle:
                # These saved finite-noise bounds were computed before this study.
                # Keep every feasible contender whose interval overlaps the best
                # upper bound. In particular, retain the exact seven-qubit incumbent.
                with (STUDY/'starts.csv').open() as entries:
                    models = {r['hash']: r for r in csv.DictReader(entries)
                              if r['code'] == self.code and float(r['mem']) == 0}
                feasible = [r for r in ranked if self.safe(pool[r['circuit']], idle)]
                for r in feasible:
                    model = models[r['circuit']]
                    assert model['readout'] == r['screen']['readout']
                cutoff = min(float(models[r['circuit']]['hi']) for r in feasible)
                shortlist = [r for r in feasible if float(models[r['circuit']]['lo']) <= cutoff]
            else:
                # Re-rank close finalists at higher statistics on a separate seed.
                # The five original routes are always eligible as fallbacks.
                eligible = (r for r in ranked if self.safe(pool[r['circuit']], idle))
                shortlist = list(islice(eligible, 8))
                shortlist.extend(r for r in ranked if r['group']=='deposited' and r['policy']=='original'
                                 and r not in shortlist and self.safe(pool[r['circuit']], idle))
            for r in shortlist:
                r['tune'] = self.measure(pool[r['circuit']],idle,'tune',holdout if idle else 50*holdout)
            winner = min(shortlist, key=lambda r:r['tune']['per_billion'])
            originals = [r for r in shortlist if r['group']=='deposited' and r['policy']=='original']
            if originals:
                original = min(originals, key=lambda r:r['tune']['per_billion'])
                old, new = original['tune'], winner['tune']
                if math.log(old['per_billion']/new['per_billion']) <= 3*math.sqrt(1/old['failures'] + 1/new['failures']):
                    winner = original
            budget = 10*holdout if idle else 50*holdout
            rows = [dict(route=r['route'], circuit=r['hash'], result=self.measure(c,idle,'basis-final',budget))
                    for r,c in bases]
            rows.append(dict(**winner,result=self.measure(pool[winner['circuit']],idle,'basis-final',budget)))
            pool[winner['circuit']].to_file(self.folder/f'basis-{label}.stim')
            report[label] = dict(screened=screened, holdout=rows, comparison=comparison(rows))
            print(self.code, 'basis', label, winner['group'], winner['policy'], comparison(rows), flush=True)
        write_json(self.folder/'basis.json', report)


def comparison(rows):
    # Familywise 95% intervals for all parent/finalist comparisons across both
    # arms, both noise models and all codes (at most 12*5 + 8*5*2 pairs).
    win = rows[-1]['result']
    refs = [r['result'] for r in rows[:-1]]
    z = NormalDist().inv_cdf(1-.05/(2*140))
    intervals = []
    for other in refs:
        if other['readout'] == win['readout']:
            intervals.append((1., 1.))
            continue
        rr = win['per_billion']/other['per_billion']
        se = math.sqrt(sum(1/r['failures']-1/r['accepted'] for r in (other,win)))
        intervals.append((rr*math.exp(-z*se),rr*math.exp(z*se)))
    baseline = min(r['per_billion'] for r in refs)
    return dict(baseline=baseline, candidate=win['per_billion'], gain=100*(1-win['per_billion']/baseline),
                ci=[100*(1-max(v[i] for v in intervals)) for i in (1,0)])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codes', nargs='+', choices=CODES)
    parser.add_argument('--screen', type=int, default=300_000_000_000)
    parser.add_argument('--holdout', type=int, default=20_000_000_000_000)
    parser.add_argument('--basis', action='store_true', help='Include the saved eight-code native and pivot bases.')
    args = parser.parse_args()
    if not (0 < args.screen <= 2**53 and 0 < args.holdout <= 2**53 // (50 if args.basis else 1)):
        parser.error('Choose positive shot budgets within the exact binomial sampling range.')
    selected_codes = args.codes or (CODES[:8] if args.basis else CODES)
    if args.basis and any(code not in CODES[:8] for code in selected_codes):
        parser.error('The saved basis panel covers the first eight codes, through distance seven.')
    for code in selected_codes:
        t = Trial(code)
        if args.basis:
            t.basis_run(args.screen,args.holdout)
        else:
            t.run(args.screen,args.holdout)
