from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app import continuous, parallel_pack as pp
from app.models import ScanResult, ImageItem, RollLayout, LayoutResult
from unittest.mock import Mock
import threading


def compete(monkeypatch, values, extra=None):
    items = [
        ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", w, h)
        for i, (w, h) in enumerate([(2, 3), (5, 6), (1, 8)])
    ]
    scan = ScanResult(Path("."), items, 3, "")

    def plan(front, tail):
        pages = [
            RollLayout(1, 10, 100, [], [], front),
            RollLayout(2, 10, tail, [], [], tail),
        ]
        return LayoutResult(
            Path("."),
            items,
            pages,
            [],
            [],
            [],
            None,
            page_mode=True,
            roll_length_cm=100,
        )

    seq = iter(values)

    def run(*args):
        return plan(*next(seq))

    def improve(r, stop, rounds=4):
        if rounds == 2 and extra:
            yield plan(*extra)

    monkeypatch.setattr(continuous, "long_roll", run)
    monkeypatch.setattr(continuous, "continue_roll", improve)
    monkeypatch.setattr(
        pp, "_preview_is_valid", lambda s, r, *args: r.rolls[-1].used_length_cm > 0
    )
    conn = Mock()
    pp._worker(
        conn, "连续长卷", scan, 10, 100, 0.3, False, True, True, threading.Event(), None
    )
    assert conn.send.call_args.args[0][0] == "ok"
    return [c.args[0][2].rolls[-1].used_length_cm for c in conn.send.call_args_list]


def test_export_cost(monkeypatch):
    assert compete(monkeypatch, [(90, 50), (60, 60), (99, 49)]) == [50, 49, 49]


def test_recovered_runner(monkeypatch):
    assert compete(monkeypatch, [(90, 50), (60, 60), (90, 55)], (98, 48)) == [
        50,
        48,
        48,
    ]


def test_invalid(monkeypatch):
    assert compete(monkeypatch, [(90, 50), (60, 0), (99, 51)]) == [50, 50]


def test_direct_fallback(monkeypatch):
    items = [
        ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", 7, 9)
        for i in range(4)
    ]
    scan = ScanResult(Path("."), items, 4, "")
    monkeypatch.setattr(continuous, "start", lambda *args: None)
    result = continuous.long_roll(scan, 10, 15, 0.3, threading.Event(), seconds=1)
    assert len(result.rolls) == 2 and pp._preview_is_valid(scan, result, 10, 15, 0.3)
