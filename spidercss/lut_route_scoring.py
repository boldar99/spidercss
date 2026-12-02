"""Fault-location counts for small-weight faults in a routed CSS preparation."""

from collections import Counter, defaultdict
import math
from itertools import product

import numpy as np
import stim

from spidercss.benchmark import _append_flag_detectors


# Each non-identity Pauli outcome at a depolarizing location is equally likely.
_OUTCOMES = {
    "DEPOLARIZE2": tuple(s for s in product("IXYZ", repeat=2) if s != ("I", "I")),
    "DEPOLARIZE1": ("X", "Y", "Z"),
    "X_ERROR": ("X",),
    "Z_ERROR": ("Z",),
}


def location_signatures(readout):
    """Propagate one physical Pauli fault per simulator lane through the routed circuit."""
    locations = []
    ops = []
    lanes = 0
    for op in readout.flattened():
        outcomes = _OUTCOMES.get(op.name)
        if outcomes is None:
            if stim.gate_data(op.name).is_noisy_gate and not stim.gate_data(op.name).produces_measurements:
                raise ValueError(f"Unsupported noise channel {op.name}")
            if stim.gate_data(op.name).produces_measurements and op.gate_args_copy():
                raise ValueError(f"Unsupported measurement noise on {op.name}")
            ops.append(op)
            continue
        targets = op.targets_copy()
        width = len(outcomes[0])
        for i in range(0, len(targets), width):
            qubits = [t.value for t in targets[i:i+width]]
            ops.append((lanes, qubits, outcomes))
            locations.append((lanes, len(outcomes), op.gate_args_copy()[0]))
            lanes += len(outcomes)

    sim = stim.FlipSimulator(batch_size=max(1, lanes), disable_stabilizer_randomization=True)
    for op in ops:
        if isinstance(op, stim.CircuitInstruction):
            sim.do(op)
        else:
            start, qubits, outcomes = op
            for offset, paulis in enumerate(outcomes):
                for q, pauli in zip(qubits, paulis):
                    if pauli != "I":
                        sim.set_pauli_flip(pauli, qubit_index=q, instance_index=start+offset)
    bits = np.vstack((sim.get_detector_flips(), sim.get_observable_flips()))
    if len(bits) < 64:
        signatures = (1 << np.arange(len(bits))) @ bits
    else:
        packed = np.packbits(bits.T, axis=1, bitorder="little")
        signatures = np.array([int.from_bytes(row.tobytes(), "little") for row in packed], dtype=object)
    for start, count, probability in locations:
        masks, counts = np.unique(signatures[start:start+count], return_counts=True)
        yield probability, masks, counts / count


def _lut_masks(checks, logicals, decoder):
    """Classify a packed syndrome followed by the raw logical readout bits."""
    n_syn = len(checks)
    n_bits = n_syn + len(logicals)
    if n_bits > 20:
        raise ValueError(f"The LUT scorer needs 2**{n_bits} readout states; it supports up to 20 bits.")
    ids = np.arange(1 << n_bits)
    syndrome = ids & ((1 << n_syn) - 1)
    syndrome_ids = np.arange(1 << n_syn)
    bits = ((syndrome_ids[:, None] >> np.arange(n_syn)) & 1).astype(np.uint8)
    corrections, valid = decoder.batch_decode_z(bits)
    corrected = ((corrections.astype(np.uint8) @ logicals.T) % 2) @ (1 << np.arange(len(logicals)))
    accepted = valid[syndrome]
    return accepted, accepted & ((ids >> n_syn) != corrected[syndrome])


def _group_by_flags(counts, readout_bits):
    groups = defaultdict(list)
    mask = (1 << readout_bits) - 1
    for signature, count in counts.items():
        groups[signature >> readout_bits].append((signature & mask, count))
    return {f: tuple(np.asarray(items, dtype=np.int64).T) for f, items in groups.items()}


def _bad_pairs(first, second, bad):
    total = 0
    for flag in first.keys() & second.keys():
        a, wa = first[flag]
        b, wb = second[flag]
        total += int(wa @ (bad[a[:, None] ^ b] @ wb))
    return total


def _bad_triples(groups, bad):
    total = 0
    keys = sorted(groups)
    for i, f in enumerate(keys):
        a, wa = groups[f]
        for g in keys[i:]:
            h = f ^ g
            if h < g or h not in groups:
                continue
            b, wb = groups[g]
            c, wc = groups[h]
            # Chunk by the first signature to keep workspace quadratic.
            pair_masks = b[:, None] ^ c
            pair_weights = wb[:, None] * wc
            failures = sum(int(w) * int(np.sum(pair_weights, where=bad[x ^ pair_masks]))
                           for x, w in zip(a, wa))
            permutations = 1 if f == h else (3 if f == g or g == h else 6)
            total += permutations * failures
    return total


def lut_fault_counts(readout, checks, logicals, decoder, *, max_faults=3):
    """Pauli-weighted counts of unflagged, incorrectly decoded 1/2/3-location faults.

    Location outcomes use integer weights summing to 15 for the benchmark's
    equiprobable two-qubit, one-qubit and measurement-flip Pauli channels.
    Only triples whose flag signatures cancel can fail on an accepted shot.
    """
    if max_faults not in (2, 3):
        raise ValueError("The routed fault counter supports up to two or three faulty locations.")
    circuit = readout.copy()
    n_syn = len(checks)
    n_readout = n_syn + len(logicals)
    _append_flag_detectors(circuit, checks.shape[1])
    n_flags = circuit.num_detectors - n_syn
    syndrome_mask = (1 << n_syn) - 1
    flag_mask = (1 << n_flags) - 1
    _, bad = _lut_masks(checks, logicals, decoder)

    # Power sums under XOR convolution. The subtractions below remove every
    # repeated physical location, even when different gates have the same signature.
    singles, same_location_pairs = Counter(), Counter()
    same_location_triples_bad = 0
    locations = 0
    for _, masks, weights in location_signatures(circuit):
        outcomes = {}
        for raw, w in zip(masks, weights):
            raw = int(raw)
            flags = (raw >> n_syn) & flag_mask
            logical = raw >> circuit.num_detectors
            key = (flags << n_readout) | (logical << n_syn) | (raw & syndrome_mask)
            outcomes[key] = round(15 * float(w))
        singles.update(outcomes)
        local_pairs = Counter()
        for a, wa in outcomes.items():
            for b, wb in outcomes.items():
                local_pairs[a ^ b] += wa * wb
        same_location_pairs.update(local_pairs)
        if max_faults == 3:
            for ab, wab in local_pairs.items():
                for c, wc in outcomes.items():
                    k = ab ^ c
                    if k < len(bad) and bad[k]:
                        same_location_triples_bad += wab * wc
        locations += 1

    first = _group_by_flags(singles, n_readout)
    b1 = sum(w for s, w in singles.items() if s < len(bad) and bad[s])
    repeated_bad = sum(w for s, w in same_location_pairs.items() if s < len(bad) and bad[s])
    b2 = _bad_pairs(first, first, bad) - repeated_bad
    counts = dict(locations=locations, lut_faults_1=b1/15, lut_faults_2=b2/(2*15**2))
    if max_faults == 3:
        repeated = _group_by_flags(same_location_pairs, n_readout)
        b3 = _bad_triples(first, bad) - 3 * _bad_pairs(first, repeated, bad) + 2 * same_location_triples_bad
        counts["lut_faults_3"] = b3/(6*15**3)
    return counts


def _accepted_up_to_four(events, n_states):
    """Sum configurations of up to four different flag-bearing mechanisms with zero flag parity."""
    odds = [(flag, x, q/(1-q)) for flag, x, q in events]
    mass = np.zeros(n_states)
    mass[0] = 1
    prefix_pairs = {}
    for k, (flag, x, w) in enumerate(odds):
        # Pairs in the table have both indices strictly smaller than k.
        for y, weight in prefix_pairs.get(flag, {}).items():
            mass[y ^ x] += weight*w
        for f, z, v in odds[k+1:]:
            pairs = prefix_pairs.get(flag ^ f)
            if pairs:
                xz, wv = x ^ z, w*v
                for y, weight in pairs.items():
                    mass[y ^ xz] += weight*wv
        for f, z, v in odds[:k]:
            key, y, weight = flag ^ f, x ^ z, w*v
            if key == 0:
                mass[y] += weight
            bucket = prefix_pairs.setdefault(key, {})
            bucket[y] = bucket.get(y, 0.0) + weight
    return mass * math.prod(1-q for _, _, q in events)


def _omitted_mass_bound(events, n_flags, projection_bits):
    """Upper-bound P(all flags zero, >=5 mechanisms) with a linear projection of the flags."""
    n = min(projection_bits, n_flags)
    if len(events) < 5:
        return 0.0
    # Every truly zero flag string projects to zero for *any* fixed map.
    # The seed only controls tightness. The bound has no sampling uncertainty.
    rng = np.random.default_rng(1729)
    columns = [1 << i for i in range(n)]
    columns.extend(map(int, rng.integers(1, 1 << n, n_flags-n)))
    ids = np.arange(1 << n)
    mass = np.zeros((6, len(ids)))
    mass[0, 0] = 1
    for flag, _, q in events:
        parity = 0
        while flag:
            bit = flag & -flag
            parity ^= columns[bit.bit_length()-1]
            flag ^= bit
        flipped = mass[:, ids ^ parity]
        mass *= 1-q
        mass[1:] += q * flipped[:-1]
        mass[5] += q * flipped[5]
    return mass[5, 0]


def _dem_events(readout, n_data):
    """Pack syndrome and logical bits below a separate mask of preparation flags."""
    circuit = readout.copy()
    n_syn = circuit.num_detectors
    _append_flag_detectors(circuit, n_data)
    flagged, unflagged = [], []
    for event in circuit.detector_error_model(approximate_disjoint_errors=False).flattened():
        if event.type != "error":
            continue
        flags = x = 0
        for target in event.targets_copy():
            if target.is_relative_detector_id():
                if target.val < n_syn:
                    x ^= 1 << target.val
                else:
                    flags ^= 1 << (target.val - n_syn)
            elif target.is_logical_observable_id():
                x ^= 1 << (target.val + n_syn)
            else:
                raise ValueError(f"Unsupported detector error target {target}")
        q, = event.args_copy()
        if flags:
            flagged.append((flags, x, q))
        else:
            unflagged.append((x, q))
    return flagged, unflagged, circuit.num_detectors - n_syn


def lut_rate_bounds(readout, checks, logicals, decoder, *, projection_bits=14):
    """Bound the finite-p conditional LUT LER under an exact Stim detector error model.

    Sum all mechanisms carrying no flags to all orders. Sum flag-bearing
    mechanisms through weight four, then bound the omitted accepted mass.
    'Mechanism' is an independent DEM event, distinct from a physical gate fault.
    """
    if not 1 <= projection_bits <= 20:
        raise ValueError("Use between 1 and 20 projected flag bits.")
    valid, bad = _lut_masks(checks, logicals, decoder)
    flagged, unflagged, n_flags = _dem_events(readout, checks.shape[1])
    if any(q == 1 for _, _, q in flagged):
        raise ValueError("The low-noise expansion requires flag-bearing mechanisms with probability below one.")
    mass = _accepted_up_to_four(flagged, len(bad))
    ids = np.arange(len(mass))
    for x, q in unflagged:
        mass = (1-q)*mass + q*mass[ids ^ x]
    accepted = mass[valid].sum()
    failures = mass[bad].sum()
    tail = _omitted_mass_bound(flagged, n_flags, projection_bits)
    # The extremal completions assign all omitted accepted mass to successes
    # or to failures, respectively.
    upper_acceptance = accepted + tail
    return dict(lut_ler_low=failures/upper_acceptance, lut_ler_high=(failures+tail)/upper_acceptance,
                lut_acceptance_low=accepted, lut_acceptance_high=upper_acceptance, omitted_mass_bound=tail)


def _flag_order(events):
    """Eliminate a flag at a time, favoring the smallest live flag frontier."""
    by_flag = defaultdict(set)
    bits = []
    for i, (flags, _, _) in enumerate(events):
        incident = []
        while flags:
            bit = flags & -flags
            flags ^= bit
            by_flag[bit].add(i)
            incident.append(bit)
        bits.append(incident)
    active = set()
    order = []
    while by_flag:
        def cost(flag):
            block = by_flag[flag]
            affected = {f for i in block for f in bits[i]}
            retire = {f for f in affected if by_flag[f] <= block}
            return len((active | affected) - retire), len(active | affected), len(block), flag

        flag = min(by_flag, key=cost)
        for i in sorted(by_flag[flag], key=lambda i: (len(bits[i]), i)):
            retire_mask = 0
            for f in bits[i]:
                by_flag[f].remove(i)
                if by_flag[f]:
                    active.add(f)
                else:
                    del by_flag[f]
                    active.discard(f)
                    retire_mask |= f
            order.append((*events[i], retire_mask))
    return order


def _suffix_flag_probabilities(ordered, n_flags, bits):
    """Project future flag flips into a small parity register and sum them exactly."""
    bits = min(bits, n_flags)
    rng = np.random.default_rng(1729)
    columns = [1 << i for i in range(bits)]
    if bits:
        columns.extend(map(int, rng.integers(1, 1 << bits, n_flags - bits)))
    projections = []
    for flags, _, _, _ in ordered:
        projection = 0
        while bits and flags:
            bit = flags & -flags
            projection ^= columns[bit.bit_length() - 1]
            flags ^= bit
        projections.append(projection)
    ids = np.arange(1 << bits)
    suffix = np.zeros((len(ordered) + 1, len(ids)))
    suffix[-1, 0] = 1
    for i in reversed(range(len(ordered))):
        q = ordered[i][2]
        later = suffix[i + 1]
        suffix[i] = (1 - q) * later + q * later[ids ^ projections[i]]
    return bits, projections, suffix


def conditional_lut_bounds(readout, checks, logicals, decoder, *, branch_cutoff=1e-20,
                           max_states=4096, projection_bits=10):
    """Propagate positive probability mass, discarding flagged shots as early as possible.

    For each independent Stim detector-error event, split the current masses into
    unchanged and flipped outcomes. When the last event touching a flag has been
    processed its value is final. A discarded state can only pass if future
    events cancel its current flag parity. A projection onto a small number of
    bits bounds that probability for every pruned state without enumerating it.
    """
    if not 0 < branch_cutoff < 1 or max_states < 1:
        raise ValueError("Use a positive state budget and a cutoff strictly between zero and one.")
    if not 0 <= projection_bits <= 12:
        raise ValueError("Use between zero and twelve projected flag bits.")
    valid, bad = _lut_masks(checks, logicals, decoder)
    flagged, unflagged, n_flags = _dem_events(readout, checks.shape[1])
    n_bits = len(checks) + len(logicals)
    ordered = _flag_order(flagged)
    bits, projections, suffix = _suffix_flag_probabilities(ordered, n_flags, projection_bits)
    projection_mask = (1 << bits) - 1
    # Pack actual flags, readout, and projected flags from high to low.
    flag_shift = n_bits + bits
    live = {0: 1.0}
    omitted = 0.0
    for i, (flag, outcome, q, retired) in enumerate(ordered):
        mask = (flag << flag_shift) | (outcome << bits) | projections[i]
        retired <<= flag_shift
        can_clear = suffix[i + 1]
        after = defaultdict(float)
        for state, mass in live.items():
            if not state & retired:
                after[state] += mass * (1-q)
            flipped = state ^ mask
            if not flipped & retired:
                branch = mass * q
                if branch < branch_cutoff:
                    omitted += branch * can_clear[flipped & projection_mask]
                else:
                    after[flipped] += branch
        if len(after) > max_states:
            keep = sorted(after, key=after.get, reverse=True)
            omitted += math.fsum(after[k] * can_clear[k & projection_mask] for k in keep[max_states:])
            live = {k:after[k] for k in keep[:max_states]}
        else:
            live = after
    mass = np.zeros(len(valid))
    for state, prob in live.items():
        mass[state >> bits] = prob
    ids = np.arange(len(mass))
    for x, q in unflagged:
        mass = (1-q)*mass + q*mass[ids ^ x]
    accepted, failures = mass[valid].sum(), mass[bad].sum()
    if accepted <= 0:
        raise ValueError("No resolved accepted probability under this noise model.")
    upper = accepted + omitted
    return dict(lut_ler_low=failures/upper, lut_ler_high=(failures+omitted)/upper,
                lut_acceptance_low=accepted, lut_acceptance_high=upper, omitted_mass_bound=omitted)


def passes_lut_fault_check(readout, checks, logicals, decoder, max_faults):
    """Check for any accepted logical failure with up to three physical faults.

    Each benchmark location supports a Pauli subgroup including identity. If two
    signatures use the same location their product is itself achievable there
    with at most one fault. This allows ignoring multiplicities for existence.
    Consecutive positive one-qubit depolarizing channels on an idle wire have
    the same single-fault support as one channel in that interval.
    """
    if not 1 <= max_faults <= 3:
        raise ValueError("Check between one and three faults.")
    compact = stim.Circuit()
    pending = set()
    for op in readout.flattened():
        if op.name == "DEPOLARIZE1":
            if op.gate_args_copy()[0] > 0:
                pending.update(t.value for t in op.targets_copy())
            continue
        flush = pending.intersection(t.value for t in op.targets_copy() if t.is_qubit_target)
        if flush:
            compact.append("DEPOLARIZE1", sorted(flush), .001)
            pending.difference_update(flush)
        compact.append(op)
    _append_flag_detectors(compact, checks.shape[1])
    _, bad = _lut_masks(checks, logicals, decoder)
    n_syn = len(checks)
    syndrome_mask = (1 << n_syn) - 1
    flag_mask = (1 << (compact.num_detectors - n_syn)) - 1
    groups = defaultdict(set)
    for p, masks, _ in location_signatures(compact):
        if p:
            for mask in map(int, masks):
                flags = (mask >> n_syn) & flag_mask
                logical = mask >> compact.num_detectors
                groups[flags].add((mask & syndrome_mask) | (logical << n_syn))
    groups = {flag: np.asarray(sorted(xs), dtype=np.intp) for flag, xs in groups.items()}

    def pair_blocks(left, right):
        # Bound temporary arrays even for long schedules with many signatures.
        stride = max(1, (1 << 18) // len(right))
        for start in range(0, len(left), stride):
            yield left[start:start + stride, None] ^ right

    if 0 in groups and bad[groups[0]].any():
        return False
    if max_faults >= 2:
        for xs in groups.values():
            if any(bad[pairs].any() for pairs in pair_blocks(xs, xs)):
                return False
    if max_faults == 3:
        keys = sorted(groups)
        for i, f in enumerate(keys):
            for g in keys[i:]:
                h = f ^ g
                if h < g or h not in groups:
                    continue
                for pairs in pair_blocks(groups[g], groups[h]):
                    if any(bad[pairs ^ x].any() for x in groups[f]):
                        return False
    return True
