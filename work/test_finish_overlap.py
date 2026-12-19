"""Early finishing must use the same seeds as the final layout selection."""
import sys, threading, multiprocessing as mp
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.early_polish import EarlyPolish
from app.models import ImageItem, Placement, RollLayout, LayoutResult, ScanResult


def sample():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 6, 6)
             for i in (1,2)]
    scan = ScanResult(Path('.'), items, 2, '')
    rolls = [RollLayout(i.index,10,10,[Placement(i,0,2,6,6,False)],[],8) for i in items]
    seed = LayoutResult(scan.folder,items,rolls,[],[],[],2,page_mode=True,
                        roll_width_cm=10,roll_length_cm=10,gap_cm=.3)
    early = EarlyPolish(mp.get_context('spawn'),.3,60,50)
    early.ready_at = early.pages_at = 0
    early.enabled = True
    return scan, seed, early


def test_history_preferred_on_ties_and_replaced_on_improvement():
    scan, seed, early = sample()
    early.saved = seed
    assert early.preferred(replace(seed)) is seed
    better = replace(seed,rolls=seed.rolls[:1])
    assert early.preferred(better) is better


@patch("app.packer.ENABLE_DETERMINISTIC", False)
def test_same_window_and_competing_windows():
    scan, seed, early = sample()
    _, _, second = sample()
    stop = threading.Event()
    with patch('app.parallel_pack.polish_competing',return_value=seed) as run:
        try:
            early.offer_pool(scan,seed,[])
            early.offer_pool(scan,seed,[])
            second.offer_pool(scan,seed,[])
            assert second.take_pages(scan,seed,stop,[]) is None
            assert early.take_pages(scan,seed,stop,[]) is seed
            assert run.call_count == 1
        finally:
            early.close()
            second.close()


@patch("app.packer.ENABLE_DETERMINISTIC", False)
def test_changed_alternate_cannot_reuse_old_result():
    scan, seed, early = sample()
    other = replace(seed,rolls=[replace(r,placements=[replace(r.placements[0],x_cm=1)]) for r in seed.rolls])
    with patch('app.parallel_pack.polish_competing',return_value=seed):
        try:
            early.offer_pool(scan,seed,[])
            assert early.take_pages(scan,seed,threading.Event(),[('new',other)]) is None
        finally:
            early.close()


@patch("app.packer.ENABLE_DETERMINISTIC", False)
def test_cancel_stops_speculation_without_reusing_partial_result():
    scan, seed, early = sample()
    started = threading.Event()
    def run(scan, seed, stop, **kwargs):
        started.set()
        stop.wait(2)
        return seed
    with patch('app.parallel_pack.polish_competing', side_effect=run):
        try:
            early.offer_pool(scan, seed, [])
            assert started.wait(1)
            thread = early.pages.thread
            cancel = threading.Event()
            cancel.set()
            assert early.take_pages(scan, seed, cancel, []) is None
            assert not thread.is_alive()
        finally:
            early.close()


@patch("app.packer.ENABLE_DETERMINISTIC", False)
def test_failure_and_invalid_layout_fall_back():
    scan, seed, early = sample()
    bad = replace(seed,rolls=seed.rolls[:1])
    with patch('app.parallel_pack.polish_competing',side_effect=[RuntimeError(),bad]):
        try:
            for _ in range(2):
                early.offer_pool(scan,seed,[])
                assert early.take_pages(scan,seed,threading.Event(),[]) is None
        finally:
            early.close()


@patch("app.packer.ENABLE_DETERMINISTIC", False)
def test_valid_shorter_result_preserves_search_metadata():
    scan, seed, early = sample()
    tail = seed.rolls[-1]
    shorter = replace(tail,placements=[replace(tail.placements[0],y_cm=0)],
                      used_length_cm=6,max_length_cm=6)
    improved = replace(seed,rolls=[seed.rolls[0],shorter],warnings=['finish'])
    with patch('app.parallel_pack.polish_competing',return_value=improved):
        try:
            early.offer_pool(scan,seed,[])
            winner = replace(seed,warnings=['search'],elapsed_sec=202)
            out = early.take_pages(scan,winner,threading.Event(),[])
            assert out.total_used_length_cm == 14 and out.elapsed_sec == 202
            assert out.warnings == ['search','finish']
        finally:
            early.close()


@patch("app.packer.ENABLE_DETERMINISTIC", True)
def test_archive_mode_does_not_start_page_finish():
    scan, seed, early = sample()
    with patch("app.early_polish._PageFinish") as job:
        early.offer_pool(scan, seed, [])
        job.assert_not_called()
        assert early.pages is None
