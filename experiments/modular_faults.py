"""Research scorer for fixed, no-reuse CSS spiders with uniform operation and zero idle noise.

Each local Pauli generator carries physical flag/readout bits and a named boundary-port
mask. An inter-spider CNOT owns one joint channel, including after its legs are rewired.
"""

from collections import Counter, defaultdict
from functools import lru_cache

import numpy as np

from spidercss.lut_route_scoring import _bad_pairs, _bad_triples, _group_by_flags
from spidercss.spider_leg_matcher import port_chains
from spidercss.utils import find_pivots_in_matrix


def set_bits(mask):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


@lru_cache(maxsize=8192)
def channel(generators):
    """Integer weights summing to 15 at one physical location, including silent outcomes."""
    if len(generators) not in (1, 2, 4):
        raise ValueError("Expected a measurement flip or one- or two-qubit depolarization")
    combinations = [0]
    for mask in generators:
        combinations += [x ^ mask for x in combinations]
    unit = 15 // (len(combinations) - 1)
    return tuple((x, n * unit) for x, n in sorted(Counter(combinations[1:]).items()))


class PortModel:
    """Cut all inter-spider CNOTs once, keeping distinct Pauli generators on both ends."""

    def _init_ports(self, order, groups, read_bits):
        self.chains = port_chains(order)
        self.groups = groups
        self.read_bits = read_bits
        self.row_chains = len({i for i, _ in order})
        self.n_edges = len(order)
        self.slot = {edge: i for i, edge in enumerate(order)}
        self.incoming = [None] * (2 * self.n_edges)
        self.halves = [None] * (2 * self.n_edges)
        self.internal = []

    def __init__(self, circuit, owners, matrix, basis, checks, logicals, order, groups):
        self._init_ports(order, groups, len(checks) + len(logicals))
        m = self.n_edges
        pivots, _ = find_pivots_in_matrix(matrix)
        cols = [q for q in range(matrix.shape[1]) if q not in pivots.values()]
        edges = {frozenset((pivots[i], cols[j])): k for k, (i, j) in enumerate(order)}
        self.internal_owners = []
        n = checks.shape[1]
        owners = {**{q: q for q in range(n)}, **owners}
        flag_count = circuit.num_measurements
        self.exit_bit = 1 << (self.read_bits + flag_count)
        self.output_mask = self.exit_bit - 1
        self.conjugate_bit = self.exit_bit << 1
        self.offset = self.conjugate_bit.bit_length()
        data_masks = [
            sum(int(bit) << i for i, bit in enumerate(col)) for col in np.vstack((checks, logicals)).T
        ]
        xs, zs = [0] * circuit.num_qubits, [0] * circuit.num_qubits
        for q, mask in enumerate(data_masks):
            (xs if basis == "Z" else zs)[q] = mask
            controls = (q in pivots.values()) == (basis == "Z")
            (xs if controls else zs)[q] |= self.exit_bit
            (zs if controls else xs)[q] |= self.conjugate_bit
        flags_seen = set()
        for op in reversed(list(circuit.flattened())):
            if op.name in ("TICK", "DETECTOR"):
                continue
            if not all(t.is_qubit_target for t in op.targets_copy()) or op.gate_args_copy():
                raise ValueError(f"Expected ideal CSS extraction with individual flags, got {op}")
            qs = [t.value for t in op.targets_copy()]
            if op.name == "CX":
                for c, t in reversed(list(zip(qs[::2], qs[1::2], strict=True))):
                    if owners[c] == owners[t]:
                        self.internal.append((xs[c], zs[c], xs[t], zs[t]))
                        self.internal_owners.append(owners[c])
                        xs[c] ^= xs[t]
                        zs[t] ^= zs[c]
                        continue
                    edge = edges[frozenset((owners[c], owners[t]))]
                    rc = edge if owners[c] in pivots.values() else edge + m
                    rt = (rc + m) % (2 * m)
                    if self.halves[rc] is not None:
                        raise ValueError("More than one connection on a port")
                    self.halves[rc], self.halves[rt] = (xs[c], zs[c]), (xs[t], zs[t])
                    self.incoming[rc], self.incoming[rt] = zs[c], xs[t]
                    xs[c] ^= 1 << (self.offset + rc)
                    zs[t] ^= 1 << (self.offset + rt)
            elif op.name in ("M", "MX"):
                for q in reversed(qs):
                    if q < n or q in flags_seen:
                        raise ValueError("Expected a distinct measured flag wire")
                    flags_seen.add(q)
                    flag_count -= 1
                    flag = 1 << (self.read_bits + flag_count)
                    if xs[q] or zs[q]:
                        raise ValueError("Expected terminal flag measurement")
                    (xs if op.name == "M" else zs)[q] = flag
                    self.internal.append((flag,))
                    # The benchmark also depolarizes the retired wire after measurement.
                    self.internal.append((0, 0))
                    self.internal_owners.extend((owners[q], owners[q]))
            elif op.name in ("R", "RX"):
                for q in reversed(qs):
                    self.internal.append((xs[q], zs[q]))
                    self.internal_owners.append(owners[q])
                    xs[q] = zs[q] = 0
            else:
                raise ValueError(f"Unsupported operation {op.name}")
        if any(x is None or x >> self.offset for x in self.incoming):
            raise ValueError("Expected a single crossing in each propagated Pauli sector")
        self.raw_incoming = tuple(self.incoming)
        self.incoming = [v & self.output_mask for v in self.raw_incoming]
        self.part_owners = (
            self.internal_owners + [pivots[i] for i, j in order] + [cols[j] for i, j in order]
        )
        self.set_parts(self.internal + self.halves)

    @classmethod
    def from_tables(cls, document, checks, logicals):
        """Bind serialized spider responses to a given syndrome/logical readout. No extraction."""
        model = cls.__new__(cls)
        order = [tuple(edge) for edge in document["edge_order"]]
        model._init_ports(
            order, dict(zip(order, document["edge_groups"], strict=True)), len(checks) + len(logicals)
        )
        tables = document["spiders"]
        flag_count = sum(len(t["binding"]["measured_flag_ids"]) for t in tables)
        model.offset = model.read_bits + flag_count
        model.output_mask = (1 << model.offset) - 1
        data_masks = [
            sum(int(bit) << i for i, bit in enumerate(col)) for col in np.vstack((checks, logicals)).T
        ]

        def bind_spider(spider):
            binding = spider["binding"]
            row = (spider["spreading_pauli"] == "X") == (document["basis"] == "Z")
            ports = {
                int(mark): model.slot[tuple(edge)] + (0 if row else model.n_edges)
                for mark, edge in binding["incident_edges"].items()
            }
            readout = data_masks[spider["owner"]]
            primary, conjugate = (readout, 0) if row else (0, readout)
            edge_masks = []
            for marks, flags in spider["edge_responses"]:
                out = sum(
                    1 << (model.read_bits + binding["measured_flag_ids"][f]) for f in set_bits(flags)
                )
                for mark in set_bits(marks):
                    out ^= (
                        primary if mark == spider["data_mark"] else (1 << (model.offset + ports[mark]))
                    )
                edge_masks.append(out)

            def lift(label):
                edge, flips_conjugate = label
                return (0 if edge is None else edge_masks[edge]) ^ (conjugate if flips_conjugate else 0)

            for labels in spider["internal_channels"]:
                model.internal.append(tuple(lift(label) for label in labels))
            for mark, labels in spider["port_cnot_halves"].items():
                model.halves[ports[int(mark)]] = tuple(lift(label) for label in labels)
            for mark, label in spider["incoming_at_port"].items():
                model.incoming[ports[int(mark)]] = lift(label)

        for spider in tables:
            bind_spider(spider)
        if any(v is None or v >> model.offset for v in model.incoming) or None in model.halves:
            raise ValueError("Incomplete port wiring or secondary transmission")
        model.set_parts(model.internal + model.halves)
        return model

    def set_parts(self, parts):
        """Bind either physical transfer masks or their graph-derived representatives."""
        self.parts = parts
        m = self.n_edges
        self.depends = defaultdict(set)
        for idx, part in enumerate(self.parts):
            for g in part:
                for port in set_bits(g >> self.offset):
                    self.depends[port].add(idx)
        self.peers = tuple((i + m) % (2 * m) for i in range(2 * m))
        self.projected = [self.project(part, self.peers) for part in self.parts]
        self.locations = [self.projected[i] for i in range(len(self.internal))]
        self.locations.extend(self.cross(i, self.peers, {}) for i in range(m))

    def project(self, part, peers):
        generators = []
        for v in part:
            out = v & self.output_mask
            for port in set_bits(v >> self.offset):
                out ^= self.incoming[peers[port]]
            generators.append(out)
        return tuple(generators)

    def cross(self, row_port, peers, updates):
        a, b = (len(self.internal) + p for p in (row_port, peers[row_port]))
        return updates.get(a, self.projected[a]) + updates.get(b, self.projected[b])

    def rewire(self, order):
        """Changes relative to the reference. The caller supplies a legal fixed-basis edge order."""
        m = self.n_edges
        if len(order) != m or set(order) != self.slot.keys():
            raise ValueError("An edge permutation must cover every connection exactly once")
        left, right = {}, {}

        for i, (old, new) in enumerate(zip(self.chains, port_chains(order), strict=True)):
            if set(old) != set(new):
                raise ValueError("Changed spider incidence")
            side = left if i < self.row_chains else right
            if side is right:
                group_order = [self.groups[e] for e in new]
                if group_order != sorted(group_order):
                    raise ValueError("A swap reversed composite-spider groups")
            for slot, edge in zip(old, new, strict=True):
                side[edge] = self.slot[slot] + (m if side is right else 0)
        peers = list(self.peers)
        for edge, a in left.items():
            b = right[edge]
            peers[a], peers[b] = b, a
        changed = [i for i, p in enumerate(peers) if p != self.peers[i]]
        dirty_parts = set()
        for i in changed:
            if self.incoming[peers[i]] != self.incoming[self.peers[i]]:
                dirty_parts.update(self.depends[i])
        updates = {i: self.project(self.parts[i], peers) for i in dirty_parts}
        n = len(self.internal)
        affected_rows = {i for i in changed if i < m}
        changes = {i: v for i, v in updates.items() if i < n}
        for i in dirty_parts:
            if i >= n:
                p = i - n
                affected_rows.add(p if p < m else peers[p])
        for i in affected_rows:
            changes[n + i] = self.cross(i, peers, updates)
        return {i: v for i, v in changes.items() if channel(v) != channel(self.locations[i])}


def histograms(locations):
    """Power sums. For one channel P, P*P = a P + b I under XOR convolution."""
    singles, repeat, cube = Counter(), Counter(), Counter()
    for loc in locations:
        n = 1 << len(loc)
        w = 15 // (n - 1)
        a, b = w * (n - 2), w * w * (n - 1)
        for x, count in channel(loc):
            singles[x] += count
            repeat[x] += a * count
            cube[x] += (a * a + b) * count
        repeat[0] += b
        cube[0] += a * b
    return singles, repeat, cube


class CountCache:
    """Exact counts and signed changes through three distinct physical locations."""

    def __init__(self, locations, bad, weight):
        if weight not in (2, 3):
            raise ValueError("Expected two- or three-fault scoring")
        if (15 * len(locations)) ** weight > np.iinfo(np.int64).max:
            raise ValueError("Weighted count exceeds the supported int64 range")
        self.locations, self.bad, self.weight = locations, bad, weight
        self.bits = len(bad).bit_length() - 1
        self.mask = len(bad) - 1
        self.s, self.t, u = histograms(locations)
        self.sg = _group_by_flags(self.s, self.bits)
        self.tg = _group_by_flags(self.t, self.bits)
        b1 = self.fail(self.s)
        b2 = _bad_pairs(self.sg, self.sg, bad) - self.fail(self.t)
        self.totals = (b1, b2 // 2)
        if weight == 3:
            b3 = _bad_triples(self.sg, bad) - 3 * _bad_pairs(self.sg, self.tg, bad) + 2 * self.fail(u)
            self.totals += (b3 // 6,)
        self.single_lookup = lru_cache(maxsize=65536)(lambda x: self.linear(self.sg, x))
        self.repeat_lookup = lru_cache(maxsize=65536)(lambda x: self.linear(self.tg, x))
        self.pair_lookup = lru_cache(maxsize=65536)(lambda x: self.pair(self.sg, x))

    def fail(self, hist):
        return sum(v for x, v in hist.items() if x <= self.mask and self.bad[x])

    def linear(self, groups, x):
        entry = groups.get(x >> self.bits)
        if entry is None:
            return 0
        ids, weights = entry
        return int(weights @ self.bad[ids ^ (x & self.mask)])

    def pair(self, groups, x):
        flags, shift = x >> self.bits, x & self.mask
        total = 0
        for f, (a, wa) in groups.items():
            h = flags ^ f
            if h < f or h not in groups:
                continue
            b, wb = groups[h]
            total += (1 if h == f else 2) * int(wa @ (self.bad[a[:, None] ^ b ^ shift] @ wb))
        return total

    def changed(self, changes):
        """Update elementary symmetric sums using signed changes of the power sums.

        Under XOR convolution, 2 e2 = S*S - T and 6 e3 = S*S*S - 3 S*T + U,
        where S, T and U sum the first, second and third powers of each individual
        location channel. The cached functions contract unchanged factors with
        the decoder. Integer numerators are in units of 15**fault_weight.
        """
        if not changes:
            return self.totals
        ds, dt, du = histograms(changes.values())
        old = histograms(self.locations[i] for i in changes)
        for new, prior in zip((ds, dt, du), old):
            new.subtract(prior)
        ds = {x: v for x, v in ds.items() if v}
        dt = {x: v for x, v in dt.items() if v}
        square = Counter()
        terms = list(ds.items())
        for i, (x, v) in enumerate(terms):
            square[0] += v * v
            for y, w in terms[:i]:
                square[x ^ y] += 2 * v * w
        b1 = self.totals[0] + self.fail(ds)
        b2 = (
            2 * sum(v * self.single_lookup(x) for x, v in ds.items()) + self.fail(square) - self.fail(dt)
        )
        assert b2 % 2 == 0
        result = (b1, self.totals[1] + b2 // 2)
        if self.weight == 3:
            dg = _group_by_flags(ds, self.bits)
            b3 = 3 * sum(v * (self.pair_lookup(x) - self.repeat_lookup(x)) for x, v in ds.items())
            square.subtract(dt)
            b3 += 3 * sum(v * self.single_lookup(x) for x, v in square.items() if v)
            b3 += (
                _bad_triples(dg, self.bad)
                - 3 * sum(v * self.linear(dg, x) for x, v in dt.items())
                + 2 * self.fail(du)
            )
            assert b3 % 6 == 0
            result += (self.totals[2] + b3 // 6,)
        return result
