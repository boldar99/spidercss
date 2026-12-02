"""Check deposited and catalog distance-nine SpiderCSS schedules in both CSS sectors.

Run from the repository root with python -m experiments.distance_nine_ft.
Stim's undecomposed detector error model gives the single-fault signatures of
the benchmark Pauli channels. Only the support matters for these FT tests.
"""
import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
from itertools import combinations, product
import json
from pathlib import Path
import random
from time import monotonic

import numpy as np
import stim

from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.lut_route_scoring import _dem_events
from spidercss.stochastic_scheduling import cnot_orders
from spidercss.utils import BENCHMARK_ROUTING_HEURISTICS, load_prep_checks


def digest(circuit):
    return hashlib.sha256(str(circuit).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Failure:
    faults: tuple  # Each (flags, output) describes a single fault signature.
    output: int
    data_weight_bound: int
    logical_difference: int


class DataErrors:
    """Reachable data-error signatures, split at weight four to limit memory."""

    def __init__(self, checks, logicals):
        matrix = np.vstack((checks, logicals))
        self.nchecks = len(checks)
        self.nlogicals = len(logicals)
        self.by_qubit = [sum(int(v) << i for i, v in enumerate(col)) for col in matrix.T]
        self.columns = set(self.by_qubit)
        self.balls = [{0}]

    def ball(self, weight):
        while len(self.balls) <= weight:
            prev = self.balls[-1]
            self.balls.append(prev | {x ^ c for x in prev for c in self.columns})
        return self.balls[weight]

    def contains(self, signature, weight):
        if weight <= 4:
            return signature in self.ball(weight)
        right = self.ball(4)
        return any(signature ^ x in right for x in self.ball(weight - 4))

    def representative(self, signature, budget):
        """Return a minimum-weight qubit support if one exists within the budget."""
        for weight in range(budget + 1):
            if self.contains(signature, weight):
                result = []
                for remaining in range(weight - 1, -1, -1):
                    q = next(i for i, c in enumerate(self.by_qubit) if self.contains(signature ^ c, remaining))
                    result.append(q)
                    signature ^= self.by_qubit[q]
                return result
        return None


def signature_groups(circuit, basis, checks, logicals, idle):
    readout = make_benchmark_readout(circuit, basis, checks, logicals, .001, idle)
    ndata = checks.shape[1]
    flagged, unflagged, _ = _dem_events(readout, ndata)
    groups = defaultdict(set)
    for flags, output, _ in flagged:
        groups[flags].add(output)
    for output, _ in unflagged:
        groups[0].add(output)
    _append_flag_detectors(readout, ndata)
    return dict(groups), readout


def minimal_neutral_blocks(groups, limit):
    """Enumerate minimal nonempty multisets of flag masks whose XOR is zero."""
    if 0 in groups:
        yield (0,)
    flags = sorted(f for f in groups if f)
    if limit >= 2:
        for f in flags:
            yield (f, f)
    if limit < 3:
        return
    pairs = defaultdict(list)
    for a, b in combinations(flags, 2):
        parity = a ^ b
        if b < parity and parity in groups:
            yield (a, b, parity)
        if limit == 4:
            # Earlier pairs have their first member < a. Requiring their second
            # member < a picks the unique (smallest two, largest two) split.
            prior = pairs[parity]
            for x, y in prior:
                if y < a:
                    yield (x, y, a, b)
            prior.append((a, b))


def check_sector(groups, data, distance, *, max_faults=None):
    limit = (distance - 1) // 2 if max_faults is None else max_faults
    if not 1 <= limit <= 4:
        raise ValueError('This experiment checks one through four faults.')
    # Every zero-flag set splits into minimal neutral blocks. A block whose
    # output is realized by <= k data errors can be replaced by those errors
    # in a primary logical completion. For the conjugate criterion these
    # blocks stay within the bound under composition by the triangle inequality.
    exceptional = {}
    known = [set() for _ in range(limit + 1)]

    def completion(output, cost):
        budget = distance - 1 - cost
        for logical in range(1, 1 << data.nlogicals):
            if data.contains(output ^ (logical << data.nchecks), budget):
                return budget, logical
        return None

    for flags in minimal_neutral_blocks(groups, limit):
        cost = len(flags)
        seen = known[cost]
        allowed = data.ball(cost)
        for values in product(*(groups[f] for f in flags)):
            output = 0
            for x in values:
                output ^= x
            if output in seen:
                continue
            seen.add(output)
            if output in allowed:
                continue
            faults = tuple(zip(flags, values))
            if not data.nlogicals:
                return Failure(faults, output, cost, 0)
            match = completion(output, cost)
            if match:
                return Failure(faults, output, *match)
            if cost < limit and (output not in exceptional or cost < len(exceptional[output])):
                exceptional[output] = faults

    # Multiple exceptional primary blocks can jointly cause a logical, even
    # if each alone passes. Repeated Pauli outcomes at one physical location
    # compose to one allowed outcome (or identity) for these benchmark channels.
    def combine(start, faults, output):
        for j in range(start, len(blocks)):
            other, extra = blocks[j]
            cost = len(faults) + len(extra)
            if cost > limit:
                break
            merged = output ^ other
            if faults and (match := completion(merged, cost)):
                return Failure(faults + extra, merged, *match)
            if cost < limit and (failure := combine(j, faults + extra, merged)):
                return failure
        return None

    blocks = sorted(exceptional.items(), key=lambda item: len(item[1]))
    return combine(0, (), 0)


def explain(readout, data, failure):
    nchecks = data.nchecks
    details = []
    injections = defaultdict(list)
    for flags, output in failure.faults:
        detectors = (flags << nchecks) | (output & ((1 << nchecks) - 1))
        targets = [stim.target_relative_detector_id(i) for i in range(detectors.bit_length()) if detectors >> i & 1]
        targets.extend(stim.target_logical_observable_id(i) for i in range(readout.num_observables)
                       if output >> (nchecks + i) & 1)
        filt = stim.DetectorErrorModel()
        filt.append('error', .001, targets)
        error, = readout.explain_detector_error_model_errors(dem_filter=filt, reduce_to_one_representative_error=True)
        loc = error.circuit_error_locations[0]
        index = loc.stack_frames[0].instruction_offset
        paulis = [p.gate_target for p in loc.flipped_pauli_product]
        injections[index].append(paulis)
        details.append(dict(flags=hex(flags), output=hex(output), instruction=index,
                            target_range_start=loc.instruction_targets.target_range_start,
                            paulis=[p.pauli_type + str(p.value) for p in paulis]))
    # Replay with all other noise disabled. A probability-one error keeps
    # Stim's noiseless reference fixed, so these are actual detector flips.
    replay = stim.Circuit()
    for index, instruction in enumerate(readout):
        if instruction.name in {'DEPOLARIZE1', 'DEPOLARIZE2', 'X_ERROR', 'Z_ERROR'}:
            for paulis in injections.get(index, ()):
                replay.append('CORRELATED_ERROR', paulis, 1)
        else:
            replay.append(instruction)
    detectors, observables = replay.compile_detector_sampler().sample(1, separate_observables=True)
    packed = sum(int(bit) << i for i, bit in enumerate((*detectors[0, :nchecks], *observables[0])))
    if detectors[0, nchecks:].any() or packed != failure.output:
        raise ValueError('The deterministic physical fault replay disagrees with its signature.')
    if data.nlogicals:
        target = failure.output ^ (failure.logical_difference << nchecks)
        support = data.representative(target, failure.data_weight_bound)
        assert support is not None
    else:
        support = data.representative(failure.output, min(8, len(details) + 2))
        assert support is None or len(support) > failure.data_weight_bound
    return dict(fault_count=len(details), output=hex(failure.output), data_weight_bound=failure.data_weight_bound,
                logical_difference=failure.logical_difference, data_representative=support,
                replayed=True, locations=details)


def starts(code):
    archive = Path('spidercss/assets/circuits/SpiderCSS')
    files = [archive / f'{code}_{route}.stim' for route in BENCHMARK_ROUTING_HEURISTICS]
    if all(file.exists() for file in files):
        for route, file in zip(BENCHMARK_ROUTING_HEURISTICS, files):
            yield route, 'deposited', stim.Circuit.from_file(file)
        return

    from experiments.scale_lut import OUTPUT, prepare

    catalog = OUTPUT / code
    manifest = catalog / 'manifest.json'
    if not manifest.exists():
        prepare(code, OUTPUT)
    basis, _, checks, _, logicals, _ = load_prep_checks(code)
    for route in json.loads(manifest.read_text())['routes']:
        circuit = stim.Circuit.from_file(catalog / 'circuits' / (route['hash'] + '.stim'))
        if digest(make_benchmark_readout(circuit, basis, checks, logicals, .001, 0)) != route['hash']:
            raise ValueError(f"Catalog readout hash mismatch for {code}/{route['heuristic']}")
        yield route['heuristic'], 'catalog', circuit


def code_sectors(code):
    basis, hc, h, _, l, d = load_prep_checks(code)
    assert d == 9
    sectors = [(basis, h, l), ('Z' if basis == 'X' else 'X', hc, np.empty((0, hc.shape[1]), dtype=np.uint8))]
    return [(b, checks, logicals, DataErrors(checks, logicals)) for b, checks, logicals in sectors]


def audit_circuit(circuit, sectors):
    verdict = {'gate_only': {}, 'memory': {}}
    for read_basis, checks, logicals, table in sectors:
        previous = None
        for label, idle in [('gate_only', 0), ('memory', .00001)]:
            groups, readout = signature_groups(circuit, read_basis, checks, logicals, idle)
            # Reuse the exact verdict only when the complete support agrees.
            if groups != previous:
                failure = check_sector(groups, table, 9)
            verdict[label][read_basis] = explain(readout, table, failure) if failure else 'pass'
            previous = groups
    return verdict


def run(code, swaps, seed, out):
    sectors = code_sectors(code)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for route, source, parent in starts(code):
        candidates = {'parent': parent}
        seen = {digest(parent)}
        # Shuffle moves reproducibly, dropping duplicate resulting circuits.
        proposed = list(cnot_orders(parent, reach=1))
        rng = random.Random(f'{seed}/{code}/{route}')
        rng.shuffle(proposed)
        for child in proposed:
            if len(candidates) > swaps:
                break
            key = digest(child)
            if key not in seen:
                seen.add(key)
                candidates[f'swap-{len(candidates)}'] = child
        for name, circuit in candidates.items():
            since = monotonic()
            rec = dict(code=code, route=route, source=source, candidate=name, circuit=digest(circuit),
                       parent=digest(parent), seed=seed, checks=audit_circuit(circuit, sectors))
            rec['seconds'] = round(monotonic() - since, 4)
            results.append(rec)
            if name != 'parent':
                circuit.to_file(out / (rec['circuit'] + '.stim'))
        (out / f'{code}.json').write_text(json.dumps(results, indent=2) + '\n')
        print(code, route, [(r['candidate'], [s if s == 'pass' else s['fault_count'] for s in r['checks']['memory'].values()])
                             for r in results if r['route'] == route], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codes', nargs='+', default=['49_1_9', '81_1_9', '41_1_9', '42_2_9'])
    parser.add_argument('--swaps', type=int, default=4)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--output', type=Path, default=Path('out/stochastic/d9-ft-audit'))
    args = parser.parse_args()
    if args.swaps < 0:
        parser.error('swaps must be nonnegative')
    for code in args.codes:
        run(code, args.swaps, args.seed, args.output)
