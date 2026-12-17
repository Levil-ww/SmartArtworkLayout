import sys, threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from app.models import ImageItem, Placement, RollLayout, LayoutResult
from app.page_compact import refine_auto

def sample(n, width=10):
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 4, 4) for i in range(n)]
    ps = [Placement(it, 0, i*4.3, 4, 4, False) for i,it in enumerate(items)]
    h = n*4.3-.3
    return LayoutResult(Path('.'),items,[RollLayout(1,width,h,ps,[],h)],[],[],[],n,
                        roll_width_cm=width,roll_length_cm=300,gap_cm=.3,page_mode=True)

def test_large_single():
    r=sample(64)
    out=refine_auto(r,threading.Event(),.2)
    assert out.total_used_length_cm < r.total_used_length_cm
    assert len({p.item.index for p in out.rolls[0].placements})==64
    assert out.rolls[0].max_length_cm==out.total_used_length_cm

def test_stop_and_manual():
    r=sample(4)
    stop=threading.Event()
    stop.set()
    assert refine_auto(r,stop,.1) is r
    stop.clear()
    r.pattern_source='manual'
    assert refine_auto(r,stop,.1) is r

def test_full_roll_capacity_preserved():
    r=sample(6)
    r.page_mode=False
    r.single_roll=True
    r.rolls[0].max_length_cm=300
    out=refine_auto(r,threading.Event(),.1)
    assert out.total_used_length_cm<r.total_used_length_cm
    assert out.rolls[0].max_length_cm==300
