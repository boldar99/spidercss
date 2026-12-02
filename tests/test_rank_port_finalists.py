import hashlib
import json

import pytest
import stim

from experiments.rank_port_finalists import candidates, save_winners


def test_selected_alternative_preserves_order_and_origin(tmp_path):
    # Scores may tie under fault counting while the full-noise ranking resolves the tie.
    circ = stim.Circuit("H 0")
    key = hashlib.sha256(str(circ).encode()).hexdigest()[:16]
    run = dict(
        code="9_1_3", basis="Z", family="logicals", route="joint_resource", method="beam",
        search_seed=81, fanout=8, budget=32, evaluations=32, best_depth=2,
        start_stim_hash="a", best_stim_hash="b", start_units=12, best_units=10,
        start_order=[[1, 2]], best_order=[[2, 3]],
        alternatives=[dict(file="alternative-1.stim", stim_hash=key, order=[[3, 4]], depth=4, score_units=10)],
    )
    (tmp_path / "result.json").write_text(json.dumps(run))
    circ.to_file(tmp_path / "alternative-1.stim")
    rows = candidates(tmp_path)
    for row, (lo, hi) in zip(rows, [(3, 5), (3, 4), (1, 2)], strict=True):
        row.update(lo=lo, hi=hi)
    out = tmp_path / "selection"
    picked, = save_winners(rows, out)
    assert picked["hash"] == key and picked["overlapping_hashes"] == 1
    saved = json.loads((out / "9_1_3/winner.json").read_text())
    assert saved["best_order"] == [[3, 4]] and saved["route"] == "joint_resource"
    assert stim.Circuit.from_file(out / "9_1_3/winner.stim") == circ
    with pytest.raises(ValueError, match="different noise models"):
        save_winners([rows[0], dict(rows[1], p_mem=1e-5)], tmp_path / "mixed-noise")
    assert not (tmp_path / "mixed-noise").exists()
    second = tmp_path / "other"
    second.mkdir()
    (second / "result.json").write_text(json.dumps(dict(run, physical_error_rate=0.002)))
    with pytest.raises(ValueError, match="Cannot pool"):
        candidates(tmp_path)
