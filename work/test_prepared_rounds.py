"""Prepared rounds must follow the original schedule and never override validation."""
from pathlib import Path
from dataclasses import replace
import queue
import sys
import threading
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from app import parallel_pack as pp
from app.anytime import search_until_stopped
from app.models import ImageItem, LayoutResult, Placement, RollLayout, ScanResult


def test_extra_rounds_require_lower_utilization_single_page_history():
    from types import SimpleNamespace
    saved = SimpleNamespace(rolls=[1], overall_utilization=0.96)
    assert not pp._needs_extra_rounds(None)
    assert pp._needs_extra_rounds(saved)
    saved.rolls.append(2)
    assert not pp._needs_extra_rounds(saved)
    saved.rolls.pop()
    saved.overall_utilization = 0.97
    assert not pp._needs_extra_rounds(saved)


def sample():
    items = [ImageItem(i,Path(str(i)),str(i),1,1,150,150,'RGB',10,10) for i in range(5)]
    scan = ScanResult(Path('.'),items,5,'')
    placements = [Placement(i,i.index*10,0,10,10,False) for i in items]
    page = RollLayout(1,50,10,placements,[],10)
    result = LayoutResult(Path('.'),items,[page],[],[],[],5,page_mode=True)
    return scan,result


def test_prepared_uses_the_same_shuffles_and_stopping_rule():
    scan,result = sample()
    stop = threading.Event()
    channel = queue.Queue()
    calls = []
    def build(s,*args,**kw):
        calls.append(([i.index for i in s.items],kw))
        return result
    args = (scan,50,20,0,False,stop)
    search_until_stopped(*args, build=build)
    reference = calls[:]
    calls.clear()
    with patch.object(pp,'_make_build_fn',return_value=build):
        pp._prepare_rounds(channel,scan,pp.ORDERS[0],50,20,0,stop)
    assert calls == reference[1:]
    calls.clear()
    def ready(index,budget):
        return pp._ready_round(channel,index,budget,scan,50,20,0)
    out = search_until_stopped(*args,build=build,prepared=ready)
    assert out.rolls == result.rolls and calls == reference[:1]


def test_invalid_missing_or_stale_results_fall_back():
    scan,result = sample()
    q = queue.Queue()
    def get():
        return pp._ready_round(q,2,15,scan,50,20,0)
    assert get() is None
    q.put((1,15,result))
    q.put((2,15,replace(result,unplaced=scan.items)))
    assert get() is None
    q.put((2,20,result))
    assert get() is None
    q.put((2,15,result))
    assert get() is result


def test_multi_page_rounds_have_the_same_order_and_budget():
    scan, result = sample()
    stop = threading.Event()
    channel = queue.Queue()
    calls = []
    def build(s,*args,**kw):
        calls.append(([i.index for i in s.items],kw))
        return result
    order = pp.ORDERS[1]
    ordered = pp._ordered_scan(scan, order)
    budgets = pp._page_budgets(ordered,50,10,True)
    search_until_stopped(ordered,50,10,0,False,stop,build=build,budgets=budgets,
                         stagnant_rounds=0,max_rounds=4)
    reference = calls[1:]
    calls.clear()
    with patch.object(pp,'_make_build_fn',return_value=build):
        pp._prepare_rounds(channel,scan,order,50,10,0,stop)
    assert calls == reference and len(calls)==3
    for index in (1,2,3):
        assert pp._ready_round(channel,index,20,scan,50,10,0) is result
    stop.set()
    with patch.object(pp,'_make_build_fn',return_value=build):
        pp._prepare_rounds(channel,scan,order,50,10,0,stop)
    assert channel.empty() and len(calls)==3


def test_extended_preparation_does_not_force_extra_search_rounds():
    scan,result = sample()
    stop = threading.Event()
    channel = queue.Queue(4)
    with patch.object(pp, '_make_build_fn') as factory:
        factory.return_value.return_value = result
        pp._prepare_rounds(channel, scan, pp.ORDERS[0], 50, 20, 0, stop, extended=True)
        assert factory.return_value.call_count == 4
    consumed = []
    def take(index, seconds):
        consumed.append(index)
        return pp._ready_round(channel,index,seconds,scan,50,20,0)
    search_until_stopped(scan,50,20,0,False,stop,build=lambda *a,**kw:result,prepared=take)
    assert consumed == [1,2]
    assert channel.qsize() == 2
