from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import threading
from dataclasses import replace
from app.parallel_pack import _preview_is_valid
from app.models import ScanResult
from app.models import ImageItem, Placement, RollLayout, LayoutResult
from app.band_exchange import optimize
from app.continuous import continue_roll


def sample():
    items = [
        ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", 10, h)
        for i, h in enumerate((5, 4, 3))
    ]
    ps = [
        Placement(item, 0, y, 10, item.actual_h_cm, False)
        for item, y in zip(items, (0, 0, 4.3))
    ]
    rolls = [
        RollLayout(1, 10, 9.3, ps[:1], [], 5),
        RollLayout(2, 10, 7.3, ps[1:], [], 7.3),
    ]
    return LayoutResult(
        Path("."),
        items,
        rolls,
        [],
        [],
        [],
        None,
        roll_width_cm=10,
        roll_length_cm=9.3,
        gap_cm=0.3,
        page_mode=True,
    )


def test_reassign_and_preserve_input():
    r = sample()
    b = next(continue_roll(r, threading.Event(), rounds=1))
    assert [len(p.placements) for p in b.rolls] == [2, 1]
    assert [p.used_length_cm for p in b.rolls] == [9.3, 3]
    assert b.rolls[-1].max_length_cm == 3
    assert sorted(p.item.index for a in b.rolls for p in a.placements) == [0, 1, 2]
    assert [p.used_length_cm for p in r.rolls] == [5, 7.3]
    assert optimize(b, 1) is b


def test_skip():
    r = sample()
    stop = threading.Event()
    stop.set()
    assert optimize(r, 1, stop=stop) is r
    assert optimize(r, 0) is r
    r.pattern_source = "saved"
    assert optimize(r, 1) is r
    r.pattern_source = ""
    r.rolls.pop()
    assert optimize(r, 1) is r


def make_pages(counts, capacity, gap):
    r = sample()
    r.items = []
    r.rolls = []
    r.gap_cm = gap
    r.roll_length_cm = capacity
    for n, count in enumerate(counts, 1):
        ps = []
        for i in range(count):
            item = replace(sample().items[0], index=len(r.items), actual_h_cm=1)
            ps.append(Placement(item, 0, i * (1 + gap), 10, 1, False))
            r.items.append(item)
        used = count * (1 + gap) - gap
        r.rolls.append(
            RollLayout(n, 10, capacity if n < len(counts) else used, ps, [], used)
        )
    return r


def check(r, b):
    scan = ScanResult(r.folder, r.items, None, "")
    assert _preview_is_valid(scan, b, 10, r.roll_length_cm, r.gap_cm)
    assert [p.index for p in b.rolls] == list(range(1, len(b.rolls) + 1))
    assert b.rolls[-1].max_length_cm == b.rolls[-1].used_length_cm


def test_large_order_can_remove_last_page():
    r = make_pages([79, 80, 1], 99.75, 0.25)
    b = optimize(r, 2)
    check(r, b)
    assert [len(p.placements) for p in b.rolls] == [80, 80]
    assert [len(p.placements) for p in r.rolls] == [79, 80, 1]


def test_zero_gap_eliminate_to_single_page():
    r = make_pages([7, 3], 10, 0)
    results = list(continue_roll(r, threading.Event()))
    assert len(results) == 1 and len(results[0].rolls) == 1
    check(r, results[0])


def test_nonadjacent_move():
    r = make_pages([8, 10, 10, 4], 10, 0)
    b = optimize(r, 1)
    check(r, b)
    assert [len(p.placements) for p in b.rolls] == [10, 10, 10, 2]
