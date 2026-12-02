"""Recompile-independent scores and finite-noise bounds for saved port-search circuits."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

import stim

from experiments.port_search_score import FaultOrderObjective
from spidercss.benchmark import _append_flag_detectors, make_benchmark_readout
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import (
    _bad_pairs,
    _group_by_flags,
    _lut_masks,
    location_signatures,
    lut_fault_counts,
    lut_rate_bounds,
)
from spidercss.utils import load_prep_checks


def _xor_product(a, b):
    out = Counter()
    for x, w in a.items():
        for y, v in b.items():
            out[x ^ y] += w * v
    return out


def verified_units(readout, h, l, decoder, weight, max_weight=None):
    max_weight = weight if max_weight is None else max_weight
    if not 2 <= weight <= max_weight <= 4:
        raise ValueError("Expected fault weights between two and four")
    ref = lut_fault_counts(readout, h, l, decoder, max_faults=min(max_weight, 3))
    lower = tuple(round(ref[f"lut_faults_{k}"] * 15**k) for k in range(1, min(max_weight, 3) + 1))
    if any(lower[: weight - 1]):
        raise ValueError(f"Unexpected lower-weight failures: {lower}")
    if max_weight < 4:
        return lower
    circ = readout.copy()
    _append_flag_detectors(circ, h.shape[1])
    bits = len(h) + len(l)
    flag_mask = (1 << (circ.num_detectors - len(h))) - 1
    syn_mask = (1 << len(h)) - 1
    singles, squares, cubes, fourths = (Counter() for _ in range(4))
    for _, masks, weights in location_signatures(circ):
        local = Counter()
        for x, w in zip(masks, weights):
            raw = int(x)
            flags = (raw >> len(h)) & flag_mask
            logical = raw >> circ.num_detectors
            local[(flags << bits) | (logical << len(h)) | (raw & syn_mask)] += round(float(w) * 15)
        singles.update(local)
        if any(lower):
            # With nonzero triple failures, quartets revisiting a location can fail.
            local2 = _xor_product(local, local)
            squares.update(local2)
            cubes.update(_xor_product(local2, local))
            fourths.update(_xor_product(local2, local2))
    pairs = Counter()
    previous = []
    for x, w in singles.items():
        pairs[0] += w * w
        for y, v in previous:
            pairs[x ^ y] += 2 * w * v
        previous.append((x, w))
    groups = _group_by_flags(pairs, bits)
    bad = _lut_masks(h, l, decoder)[1]
    n = _bad_pairs(groups, groups, bad)
    if any(lower):
        # Newton's identity for four distinct locations in the XOR convolution algebra.
        two = _group_by_flags(squares, bits)
        n -= 6 * _bad_pairs(groups, two, bad)
        n += 3 * _bad_pairs(two, two, bad)
        n += 8 * _bad_pairs(_group_by_flags(singles, bits), _group_by_flags(cubes, bits), bad)
        n -= 6 * sum(v for s, v in fourths.items() if s < len(bad) and bad[s])
    assert n % 24 == 0
    return (*lower, n // 24)


def audit(root, output, projection_bits):
    rows = []
    cache = {}
    for rec in sorted(root.rglob("result.json")):
        r = json.loads(rec.read_text())
        basis, _, h, _, l, d = load_prep_checks(r["code"], r["basis"])
        weight = r["fault_weight"]
        p = r.get("physical_error_rate", 0.001)
        objective = FaultOrderObjective(weight, r.get("fault_orders", 1), p)
        for which in ("start", "best"):
            key = (r["code"], r[which + "_stim_hash"], basis, weight, objective.max_weight, p)
            if key not in cache:
                decoder = LutDecoder(h, max_decodable_weight=(d - 1) // 2 if d % 2 == 0 else None)
                circ = stim.Circuit.from_file(rec.parent / f"{which}.stim")
                if hashlib.sha256(str(circ).encode()).hexdigest()[:16] != key[1]:
                    raise ValueError(f"Circuit hash mismatch: {rec}")
                ro = make_benchmark_readout(circ, basis, h, l, p, 0)
                counts = verified_units(ro, h, l, decoder, weight, objective.max_weight)
                b = lut_rate_bounds(ro, h, l, decoder, projection_bits=projection_bits)
                cache[key] = dict(
                    readout_hash=hashlib.sha256(str(ro).encode()).hexdigest()[:16],
                    units=counts[weight - 1],
                    units_by_weight=list(counts),
                    score_units=objective.score(counts),
                    ler_lo=b["lut_ler_low"] * 1e9,
                    ler_hi=b["lut_ler_high"] * 1e9,
                    accept_lo=b["lut_acceptance_low"],
                    accept_hi=b["lut_acceptance_high"],
                )
            item = cache[key]
            if item["units"] != r[which + "_units"]:
                raise ValueError(f"Modular/full circuit disagreement at {rec}: {which}, {item}")
            for field in ("units_by_weight", "score_units"):
                if which + "_" + field in r and item[field] != r[which + "_" + field]:
                    raise ValueError(f"Modular/full circuit disagreement at {rec}: {which} {field}")
            rows.append(
                dict(
                    code=r["code"],
                    method=r["method"],
                    seed=r["search_seed"],
                    budget=r["budget"],
                    role=which,
                    stim_hash=key[1],
                    **item,
                    record=str(rec),
                )
            )
    if not rows:
        raise ValueError("No search runs found")
    with output.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(f"Checked {len(rows) // 2} runs and {len(cache)} circuit/objective combinations", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--projection-bits", type=int, default=16)
    args = ap.parse_args()
    audit(args.root, args.output, args.projection_bits)
