"""Select a compiled port schedule for each code by its finite-noise conditional LUT error rate."""

import argparse
import csv
import hashlib
import json
import shutil
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

import stim

from spidercss.benchmark import make_benchmark_readout
from spidercss.lut_decoder import LutDecoder
from spidercss.lut_route_scoring import lut_rate_bounds
from spidercss.utils import load_prep_checks


def candidates(root):
    rows = []
    settings = {}
    for path in sorted(root.rglob("result.json")):
        run = json.loads(path.read_text())
        code = run["code"]
        basis = run["basis"]
        p = run.get("physical_error_rate", 0.001)
        if settings.setdefault(code, (basis, p)) != (basis, p):
            raise ValueError(f"Cannot pool different preparation bases or physical error rates for {code}")
        common = dict(
            code=code, basis=basis, family=run["family"], route=run["route"], method=run["method"],
            seed=run["search_seed"], fanout=run.get("fanout"), budget=run["budget"],
            evaluations=run["evaluations"], record=str(path), p=p, start_hash=run["start_stim_hash"],
        )
        for label in ("start", "best"):
            rows.append(dict(
                **common, role=label, hash=run[f"{label}_stim_hash"], file=str(path.parent / f"{label}.stim"),
                depth=0 if label == "start" else run["best_depth"],
                score_units=run.get(f"{label}_score_units", run[f"{label}_units"]),
            ))
        for i, alternative in enumerate(run.get("alternatives", []), 1):
            rows.append(dict(
                **common, role=f"alternative-{i}", hash=alternative["stim_hash"],
                file=str(path.parent / alternative["file"]), depth=alternative["depth"],
                score_units=alternative["score_units"],
            ))
    if not rows:
        raise ValueError(f"No saved search runs under {root}")
    return rows


def finite_rate(row, projection_bits, p_mem=0):
    circuit = stim.Circuit.from_file(row["file"])
    if hashlib.sha256(str(circuit).encode()).hexdigest()[:16] != row["hash"]:
        raise ValueError(f"Circuit hash mismatch in {row['file']}")
    basis, _, h, _, logicals, d = load_prep_checks(row["code"], row["basis"])
    decoder = LutDecoder(h, max_decodable_weight=None if d % 2 else (d - 1) // 2)
    readout = make_benchmark_readout(circuit, basis, h, logicals, row["p"], p_mem)
    bounds = lut_rate_bounds(readout, h, logicals, decoder, projection_bits=projection_bits)
    return 1e9 * bounds["lut_ler_low"], 1e9 * bounds["lut_ler_high"]


def winner(rows):
    # Stable tie breaking also makes the chosen order replayable when routes have the same circuit.
    return min(rows, key=lambda r: (r["hi"], r["hash"], r["record"], r["role"]))


def write_csv(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def save_winners(rows, output):
    settings = {}
    for row in rows:
        target = (row["basis"], row["p"], row.get("p_mem", 0))
        if settings.setdefault(row["code"], target) != target:
            raise ValueError(f"Cannot rank different noise models or preparation bases for {row['code']}")
    output.mkdir(exist_ok=True, parents=True)
    write_csv(output / "candidates.csv", rows)
    winners = []
    for code in dict.fromkeys(r["code"] for r in rows):
        group = [r for r in rows if r["code"] == code]
        pick = winner(group)
        path = Path(pick["record"])
        run = json.loads(path.read_text())
        role = pick["role"]
        if role in ("start", "best"):
            order = run[f"{role}_order"]
        else:
            index = int(role.removeprefix("alternative-")) - 1
            order = run["alternatives"][index]["order"]
        folder = output / code
        folder.mkdir(exist_ok=True)
        circuit = stim.Circuit.from_file(pick["file"])
        if hashlib.sha256(str(circuit).encode()).hexdigest()[:16] != pick["hash"]:
            raise ValueError(f"Selected circuit hash mismatch in {pick['file']}")
        shutil.copyfile(pick["file"], folder / "winner.stim")
        record = dict(
            code=code, family=pick["family"], route=pick["route"], basis=pick["basis"],
            best_order=order, best_stim_hash=pick["hash"], physical_error_rate=pick["p"],
            idle_error_rate=pick.get("p_mem", 0), ler_low=pick["lo"] * 1e-9,
            ler_high=pick["hi"] * 1e-9, source=str(path), role=role,
        )
        (folder / "winner.json").write_text(json.dumps(record, indent=2) + "\n")
        winners.append(dict(
            **pick, group_lower=min(r["lo"] for r in group),
            overlapping_hashes=len({r["hash"] for r in group if r["lo"] <= pick["hi"]}),
        ))
    write_csv(output / "winners.csv", winners)
    return winners


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("search", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--projection-bits", type=int, default=14)
    parser.add_argument("--p-mem", type=float, default=0, help="Idle noise used for ranking the compiled finalists.")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.workers < 1 or not 1 <= args.projection_bits <= 20 or not 0 <= args.p_mem <= 1:
        parser.error("Use positive workers, 1 to 20 projection bits, and an idle probability in [0, 1].")
    rows = candidates(args.search)
    unique = {(r["code"], r["hash"]): r for r in rows}
    evaluate = partial(finite_rate, projection_bits=args.projection_bits, p_mem=args.p_mem)
    with ProcessPoolExecutor(args.workers) as pool:
        bounds = dict(zip(unique, pool.map(evaluate, unique.values()), strict=True))
    for r in rows:
        r["p_mem"] = args.p_mem
        r["lo"], r["hi"] = bounds[r["code"], r["hash"]]
    for r in save_winners(rows, args.output):
        print(f"{r['code']} {r['route']} [{r['lo']:.7g}, {r['hi']:.7g}] failures/billion accepted")


if __name__ == "__main__":
    main()
