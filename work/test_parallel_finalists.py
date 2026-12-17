from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.parallel_pack import _alternate, polish_competing
from app.models import LayoutResult
from dataclasses import replace
from types import SimpleNamespace
import threading


def seed(x):
    p = SimpleNamespace(x_cm=x, y_cm=0, w_cm=10, h_cm=20)
    page = SimpleNamespace(placements=[p])
    return LayoutResult(
        Path("."),
        [],
        [page, page],
        [],
        [],
        [],
        None,
        roll_width_cm=144.1,
        roll_length_cm=2950,
        gap_cm=0.3,
        page_mode=True,
    )


def test_skip_duplicate_and_incompatible():
    a, b = seed(0), seed(1)
    pool = [
        ("copy", seed(0)),
        ("other width", replace(b, roll_width_cm=162)),
        ("pattern", replace(b, pattern_source="manual")),
        ("valid", b),
    ]
    chosen = _alternate(a, pool)
    assert chosen.rolls is b.rolls and "valid" in chosen.warnings[-1]
    assert not b.warnings and _alternate(a, pool[:-1]) is None


def test_cancel():
    stop = threading.Event()
    stop.set()
    a = seed(0)
    assert polish_competing(None, a, stop, finalists=[("other", seed(1))]) is a
