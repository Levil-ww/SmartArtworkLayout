"""Check that shuffled rounds reuse identical dynamic candidates, not layouts."""
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app import pages
from app.parallel_pack import _make_build_fn
from app.models import ImageItem, ScanResult


def test_one_dynamic_search_per_worker():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 8, 8)
             for i in range(3)]
    scan = ScanResult(Path('.'), items, 3, '')
    actual = pages._pack_dynamic_pages
    def probe(scan, width, length, gap, **kwargs):
        rects = [pages._ItemRect(i, 800, 800) for i in scan.items]
        return pages._dynamic_starts(rects, 1000, 1000, gap, kwargs['budget_sec'],
                                     kwargs.get('dynamic_cache'))
    with patch.object(pages, '_pack_dynamic_pages', wraps=actual) as dynamic:
        with patch.object(pages, 'build_fixed_pages', side_effect=probe):
            build = _make_build_fn(True, True)
            a = build(scan, 10, 10, 30, budget_sec=120)
            scan.items.reverse()
            b = build(scan, 10, 10, 30, budget_sec=20)
            assert a == b and dynamic.call_count == 1
            build(scan, 10, 10, 31, budget_sec=20)
            assert dynamic.call_count == 2
            build(scan, 10, 10, 31, budget_sec=12)
            assert dynamic.call_count == 3
            scan.items[0].index = scan.items[1].index
            build(scan, 10, 10, 30, budget_sec=20)
            build(scan, 10, 10, 30, budget_sec=20)
            assert dynamic.call_count == 5


def test_different_orders_really_generate_the_same_seeds():
    rects = [pages._ItemRect(ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB',
                                         w/100, h/100), w, h)
             for i, (w,h) in enumerate([(530,680), (530,680), (400,510), (420,420),
                                         (1000,250), (680,530), (270,950)])]
    def geometry(inputs, budget):
        starts = pages._dynamic_starts(inputs, 1000, 1000, 30, budget, None)
        return [[[(p.item.index, p.x, p.y, p.w, p.h, p.rotated) for p in page.placements]
                 for page in seed] for seed in starts]
    reference = geometry(rects, 120)
    assert reference and len(reference[0]) > 1
    assert geometry(rects[::-1], 20) == reference
    assert geometry(rects[2:] + rects[:2], 15) == reference

def test_prepared_candidates_are_identical_and_rebound():
    import copy
    import queue
    from app import strip_search
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 6, 5)
             for i in range(5)]
    rects = [pages._ItemRect(i, 600, 500) for i in reversed(items)]
    channel = queue.Queue()
    cache = {}
    assert pages._receive_preparation(channel, rects, (1000, 1500, 30), 120, cache) is None
    with patch.object(pages, '_strip_steps', return_value=250):
        pages._prepare_dynamic([channel], copy.deepcopy(items), 10, 15, .3)
    prepared = pages._receive_preparation(channel, rects, (1000, 1500, 30), 120, cache)
    assert prepared
    seeds = pages._dynamic_starts(rects, 1000, 1500, 30, 120, None)
    # Intermediate unplaced lists follow scan order. Only converted pages feed the search.
    cached = next(iter(cache.values()))
    assert [pages._dynamic_pages(x, 10, 15) for x in cached] == [
        pages._dynamic_pages(x, 10, 15) for x in seeds]
    expected = []
    for seed in seeds:
        layout = pages._dynamic_pages(seed, 10, 15)
        layout = strip_search.improve(layout, 10, 15, .3, 250)
        layout = strip_search.refine_cut(layout, 10, 15, .3, 200)
        expected.append(strip_search.reverse_refine(layout, 10, 15, .3, 100))
    assert prepared == expected
    assert all(p.item is items[p.item.index] for seed in prepared for page in seed
               for p in page.placements)
    channel.put(((1000, 1500, 30), seeds, expected))
    assert pages._receive_preparation(channel, rects[:-1], (1000, 1500, 30), 120, {}) is None
