from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import threading
from dataclasses import replace
from app.models import LayoutResult, RollLayout
from app import parallel_pack, strip_search


def seed(n):
    page = RollLayout(1, 144, 100, [None] * n, [], 100)
    return LayoutResult(
        Path("."),
        [],
        [page],
        [],
        [],
        [],
        None,
        roll_width_cm=144,
        roll_length_cm=2950,
        gap_cm=0.3,
        page_mode=True,
    )


def test_skip(monkeypatch):
    def fail(*a, **kw):
        raise AssertionError

    monkeypatch.setattr(strip_search, "refine_blocks", fail)
    for a in [
        seed(60),
        seed(181),
        replace(seed(89), pattern_source="ref"),
        replace(seed(89), unplaced=[1]),
        replace(seed(89), filler_indices=[1]),
    ]:
        assert parallel_pack.polish_large_page(None, a, threading.Event()) is a
    stop = threading.Event()
    stop.set()
    a = seed(89)
    assert parallel_pack.polish_large_page(None, a, stop) is a


def test_choose_valid(monkeypatch):
    for n in [61, 89, 180]:
        a = seed(n)
        values = iter([98, 99, 101] + [100] * 21)
        monkeypatch.setattr(
            strip_search,
            "refine_blocks",
            lambda *args, **kw: [replace(a.rolls[0], used_length_cm=next(values))],
        )
        monkeypatch.setattr(
            parallel_pack,
            "_preview_is_valid",
            lambda s, r, *args: r.total_used_length_cm != 98,
        )
        b = parallel_pack.polish_large_page(None, a, threading.Event())
        assert b.total_used_length_cm == b.rolls[0].max_length_cm == 99
        assert a.total_used_length_cm == 100
