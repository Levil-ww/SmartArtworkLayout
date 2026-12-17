from pathlib import Path
import sys, threading, time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))
from app.models import ImageItem, Placement, RollLayout, LayoutResult
from app.page_compact import compact, sweep
from app.layout_history import _quality

def sample():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", 4, 4) for i in range(2)]
    rolls = [RollLayout(i.index+1, 10, 10 if not i.index else 4,
                        [Placement(i, 5, 0, 4, 4, False)], [], 4) for i in items]
    return LayoutResult(Path("."), items, rolls, [], [], [], 2, roll_width_cm=10,
                        roll_length_cm=10, gap_cm=.3, page_mode=True)

def test_compact_and_cache():
    r = sample()
    stop = threading.Event()
    out = compact(r, stop)
    assert _quality(out) < _quality(r)
    assert out.rolls[0].placements[0].x_cm == 0
    assert r.rolls[0].placements[0].x_cm == 5
    stop.set()
    assert compact(r, stop) is r

def test_sweep():
    r = sample()
    assert sweep(r, time.monotonic()-1) is r
    out = sweep(r, time.monotonic()+.1)
    assert len(out.rolls) == 1 and out.rolls[0].max_length_cm == 4
    assert sorted(p.x_cm for p in out.rolls[0].placements) == [0, 4.3]

def test_one_page_final_compacts_even_without_length_gain(monkeypatch):
    from app import ui
    r = sample()
    r.rolls = r.rolls[:1]
    r.items = r.items[:1]
    r.rolls[0].max_length_cm = 4
    monkeypatch.setattr(ui, "polish_single_roll", lambda result, *args, **kwargs: result)
    out = ui._polish_final(None, r, .3, threading.Event(), lambda msg: None, None)
    assert out.rolls[0].placements[0].x_cm == 0
    assert _quality(out) < _quality(r)
    assert out.total_used_length_cm == r.total_used_length_cm
