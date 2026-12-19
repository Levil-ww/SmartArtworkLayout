"""Automatic page layout can reuse a verified result without launching search."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from app import layout_history as hist, ui
from app.models import ImageItem, LayoutResult, Placement, RollLayout, ScanResult


@pytest.mark.parametrize("width,force,change,reuse", [
    (97, False, "", True),
    (96.99, False, "", False),
    (98, True, "", False),
    (98, False, "file", False),
    (98, False, "gap", False),
    (98, False, "invalid", False),
])
def test_fast_history(tmp_path, monkeypatch, width, force, change, reuse):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ui, "_diag_log", lambda msg: None)
    path = tmp_path / "sample.jpg"
    path.write_bytes(b"original")
    item = ImageItem(1, path, path.name, 1, 1, 150, 150, "RGB", width, 10)
    scan = ScanResult(tmp_path, [item], 1, "")
    roll = RollLayout(1, 100, 100, [Placement(item, 0, 0, width, 10, False)], [], 10)
    saved = LayoutResult(tmp_path, [item], [roll], [], [], [], 1, page_mode=True,
                         roll_width_cm=100, roll_length_cm=100, gap_cm=.3)
    key = hist.fingerprint(scan, 100, 100, .3, False, True, True)
    cache = hist._history_path(key, None)
    cache.parent.mkdir(parents=True)
    if change == "invalid":
        roll.placements[0].x_cm = 5
    cache.write_text(json.dumps(hist._encode(saved)), encoding="utf8")
    if change == "file":
        path.write_bytes(b"modified")
    search = Mock(side_effect=RuntimeError("search started"))
    monkeypatch.setattr(ui, "run_parallel_best", search)
    worker = ui.ParallelLayoutWorker(scan, 100, 100, .4 if change == "gap" else .3,
                                     page_mode=True, cpsat_cutting=True, force_search=force)
    results, failures = [], []
    worker.done.connect(results.append)
    worker.failed.connect(failures.append)
    worker.run()
    if reuse:
        search.assert_not_called()
        assert not failures and results == [saved] and worker.reused_history
    else:
        search.assert_called_once()
        assert not results and "search started" in failures[0]
