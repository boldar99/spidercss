"""Exact LUT fault counts through weight four using pairs with equal flag parity."""

from collections import Counter
from fractions import Fraction
from functools import lru_cache
from math import inf

import numpy as np
from numba import njit, types
from numba.typed import Dict

from experiments.modular_faults import channel

_FLAG_KEY = types.UniTuple(types.uint64, 2)


class FaultOrderObjective:
    """Rank schedules at fixed physical location count under uniform operation noise."""

    def __init__(self, leading_weight, orders=1, p=0.001):
        self.leading_weight = leading_weight
        self.max_weight = leading_weight + orders - 1
        if orders not in (1, 2) or leading_weight < 2 or self.max_weight > 4:
            raise ValueError("Supported objectives use one or two fault orders between weights 2 and 4")
        if not 0 < p < 1:
            raise ValueError("The physical fault probability must be between zero and one")
        self.leading_multiplier = 1
        self.next_multiplier = 0
        if orders == 2:
            rate = Fraction(str(p))
            ratio = rate / (15 * (1 - rate))
            self.leading_multiplier = ratio.denominator
            self.next_multiplier = ratio.numerator
        self.divisor = self.leading_multiplier * 15**leading_weight

    def score(self, units):
        if len(units) != self.max_weight:
            raise ValueError("Fault count vector does not cover the requested weights")
        if any(units[:self.leading_weight - 1]):
            return inf
        value = int(units[self.leading_weight - 1]) * self.leading_multiplier
        if self.next_multiplier:
            value += int(units[-1]) * self.next_multiplier
        return value


@njit(cache=True)
def _group_pairs64(high, low, quartic):
    labels = Dict.empty(_FLAG_KEY, types.int64)
    for g in range(len(low)):
        labels[(high[g], low[g])] = g
    pair = np.empty((len(low), len(low)), np.int32)
    for g in range(len(low)):
        for h in range(g + 1):
            key = (high[g] ^ high[h], low[g] ^ low[h])
            idx = labels.get(key, -1)
            if quartic and idx < 0:
                idx = len(labels)
                labels[key] = idx
            pair[g, h] = idx
    return pair, len(labels)


@lru_cache(maxsize=4)
def _group_pairs(flags, quartic):
    if flags[-1].bit_length() <= 128:
        high = np.array([f >> 64 for f in flags], np.uint64)
        low = np.array([f & ((1 << 64) - 1) for f in flags], np.uint64)
        return _group_pairs64(high, low, quartic)
    labels = {f: g for g, f in enumerate(flags)}
    pair = np.empty((len(flags), len(flags)), np.int32)
    for g, f in enumerate(flags):
        for h in range(g + 1):
            value = f ^ flags[h]
            pair[g, h] = labels.setdefault(value, len(labels)) if quartic else labels.get(value, -1)
    return pair, len(labels)


@njit(cache=True)
def _contract(x, moments, starts, pair, n_buckets, bad, weight):
    # S,T,U,V are sums of individual channels raised to powers 1..4 under XOR.
    # Group 0 is the zero-flag group. Pairs contribute in both index orders.
    g_count = len(starts) - 1
    b1 = t1 = u1 = v1 = s2 = st = su = t2 = s3 = s2t = s4 = 0
    for i in range(starts[1]):
        if bad[x[i]]:
            b1 += moments[i, 0]
            t1 += moments[i, 1]
            if weight >= 3:
                u1 += moments[i, 2]
            if weight == 4:
                v1 += moments[i, 3]
    capacity = np.zeros(n_buckets + 1, np.int64)
    for g in range(g_count):
        for i in range(starts[g], starts[g + 1]):
            for j in range(starts[g], starts[g + 1]):
                if bad[x[i] ^ x[j]]:
                    s2 += moments[i, 0] * moments[j, 0]
                    if weight >= 3:
                        st += moments[i, 0] * moments[j, 1]
                    if weight == 4:
                        su += moments[i, 0] * moments[j, 2]
                        t2 += moments[i, 1] * moments[j, 1]
        if weight == 4:
            ng = starts[g + 1] - starts[g]
            for h in range(g + 1):
                nh = starts[h + 1] - starts[h]
                capacity[pair[g, h] + 1] += ng * (ng + 1) // 2 if g == h else ng * nh
    offsets = np.cumsum(capacity)
    pos = offsets.copy()
    px = np.empty(offsets[-1], np.int32)
    pw = np.empty(offsets[-1], np.int64)
    if weight >= 3:
        for g in range(g_count):
            for h in range(g + 1):
                bucket = pair[g, h]
                if bucket < 0:
                    continue
                for i in range(starts[g], starts[g + 1]):
                    end = i + 1 if g == h else starts[h + 1]
                    for j in range(starts[h], end):
                        mask = x[i] ^ x[j]
                        w = moments[i, 0] * moments[j, 0] * (1 if i == j else 2)
                        if weight == 4:
                            slot = pos[bucket]
                            px[slot], pw[slot] = mask, w
                            pos[bucket] += 1
                        if bucket < g_count:
                            for k in range(starts[bucket], starts[bucket + 1]):
                                if bad[mask ^ x[k]]:
                                    s3 += w * moments[k, 0]
                                    if weight == 4:
                                        s2t += w * moments[k, 1]
    if weight == 4:
        # Merge equal readouts within each flag bucket before pairing the pairs.
        freq = np.zeros(len(bad), np.int64)
        touched = np.empty(len(bad), np.int32)
        for bucket in range(n_buckets):
            count = 0
            for j in range(offsets[bucket], offsets[bucket + 1]):
                z = px[j]
                if freq[z] == 0:
                    touched[count] = z
                    count += 1
                freq[z] += pw[j]
            for i in range(count):
                a = touched[i]
                inner = 0
                for j in range(i):
                    b = touched[j]
                    if bad[a ^ b]:
                        inner += freq[b]
                s4 += freq[a] * (2 * inner + (freq[a] if bad[0] else 0))
            for i in range(count):
                freq[touched[i]] = 0
    # Newton identities exclude repeated physical locations, including the two halves of a CX.
    return (
        b1,
        (s2 - t1) // 2,
        (s3 - 3 * st + 2 * u1) // 6,
        (s4 - 6 * s2t + 3 * t2 + 8 * su - 6 * v1) // 24,
    )


@lru_cache(maxsize=16384)
def _physical_terms(loc):
    return tuple(((s, len(loc)), v) for s, v in channel(loc))


class RouteScorer:
    def __init__(self, locations, bad, weight):
        if weight not in (2, 3, 4):
            raise ValueError("Supported fixed fault weights are 2, 3 and 4")
        if (15 * len(locations)) ** weight * {2: 2, 3: 6, 4: 24}[weight] > np.iinfo(np.int64).max:
            raise ValueError("Moment bound exceeds int64")
        self.weight, self.bad, self.locations = weight, bad, locations
        self.bits = len(bad).bit_length() - 1
        self.base = Counter()
        channel_types = Counter(map(len, locations))
        for loc in locations:
            for key, v in _physical_terms(loc):
                self.base[key] += v
        # For a physical channel P, P^2 = aP+bI. Iterate to obtain P^k = cP+dI.
        self.coeff = np.zeros((5, 4), np.int64)
        self.zero = np.zeros(4, np.int64)
        for size, num in channel_types.items():
            n = 2**size
            w = 15 // (n - 1)
            a, b = w * (n - 2), w * w * (n - 1)
            c, d = 1, 0
            for k in range(weight):
                self.coeff[size, k] = c
                self.zero[k] += num * d
                c, d = c * a + d, c * b

    def count(self, changes):
        counts = self.base.copy()
        for idx, new in changes.items():
            old = self.locations[idx]
            if len(new) != len(old):
                raise ValueError("Port moves must preserve the physical channel type")
            for key, v in _physical_terms(old):
                counts[key] -= v
            for key, v in _physical_terms(new):
                counts[key] += v
        entries = sorted((s, k, v) for (s, k), v in counts.items() if v)
        if not entries or entries[0][0] != 0:
            entries.insert(0, (0, 1, 0))
        flags = []
        starts = []
        masks = []
        records = []
        read_mask = (1 << self.bits) - 1
        last = -1
        for s, k, v in entries:
            if s != last:
                flag = s >> self.bits
                if not flags or flags[-1] != flag:
                    starts.append(len(masks))
                    flags.append(flag)
                masks.append(s & read_mask)
                records.append([0, 0, 0])
                last = s
            records[-1][{1: 0, 2: 1, 4: 2}[k]] = v
        starts.append(len(masks))
        moments = np.asarray(records, np.int64) @ self.coeff[[1, 2, 4], :]
        moments[0] += self.zero
        pair, buckets = _group_pairs(tuple(flags), self.weight == 4)
        return _contract(
            np.asarray(masks, np.int32),
            moments,
            np.asarray(starts),
            pair,
            buckets,
            self.bad,
            self.weight,
        )[: self.weight]
