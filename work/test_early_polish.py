import multiprocessing as mp
from dataclasses import replace
from pathlib import Path
import sys
import threading
import time
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.early_polish import EarlyPolish
from app.models import ImageItem, LayoutResult, Placement, RollLayout, ScanResult


def sample():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 4, 4)
             for i in range(2)]
    scan = ScanResult(Path('.'), items, 2, '')
    places = [Placement(item, 0, i*5, 4, 4, False) for i, item in enumerate(items)]
    roll = RollLayout(1, 10, 10, places, [], 9)
    seed = LayoutResult(Path('.'), items, [roll], [], [], [], 2,
                        roll_width_cm=10, roll_length_cm=10, gap_cm=1)
    early = EarlyPolish(mp.get_context('spawn'), 1, .1, .1)
    return early, scan, seed


def ready(early, seed, out):
    early.seed = seed
    early.reader = Mock()
    early.reader.recv.return_value = out
    early.deadline = time.monotonic() + 1


def test_shorter_valid_result_preserves_winner_metadata():
    early, scan, seed = sample()
    a,b = seed.rolls[0].placements
    roll = replace(seed.rolls[0], placements=[a, replace(b, x_cm=5, y_cm=0)], used_length_cm=4)
    ready(early, seed, replace(seed, rolls=[roll], warnings=['shorter']))
    winner = replace(seed, warnings=['winner'], elapsed_sec=200)
    result = early.take(scan, winner, threading.Event())
    assert result.rolls == [roll] and result.elapsed_sec == 200
    assert result.warnings == ['winner', 'shorter']


def test_changed_geometry_falls_back_even_on_equal_length():
    early, scan, seed = sample()
    ready(early, seed, seed)
    a,b = seed.rolls[0].placements
    winner = replace(seed, rolls=[replace(seed.rolls[0], placements=[replace(a, x_cm=1), b])])
    assert early.take(scan, winner, threading.Event()) is None
    assert early.reader is None


def test_invalid_or_failed_or_stopped_falls_back():
    early, scan, seed = sample()
    a,b = seed.rolls[0].placements
    bad = replace(seed.rolls[0], placements=[a, replace(b, y_cm=0)], used_length_cm=4)
    ready(early, seed, replace(seed, rolls=[bad]))
    assert early.take(scan, seed, threading.Event()) is None
    ready(early, seed, seed)
    early.reader.recv.side_effect = EOFError
    assert early.take(scan, seed, threading.Event()) is None
    ready(early, seed, seed)
    stop = threading.Event()
    stop.set()
    assert early.take(scan, seed, stop) is None


def test_spawn_and_cleanup():
    early, scan, seed = sample()
    early.enabled = True
    early.offer(seed)
    assert early.proc is None
    early.ready_at = 0
    early.offer(seed)
    proc = early.proc
    assert proc is not None
    early.offer(seed)
    assert early.proc is proc
    result = early.take(scan, seed, threading.Event())
    assert result is not None and result.total_used_length_cm <= 9
    assert not proc.is_alive()


def test_replacing_or_cancelling_seed_stops_process():
    early, scan, seed = sample()
    early.enabled = True
    early.ready_at = 0
    early.offer(seed)
    first = early.proc
    try:
        early.offer(replace(seed, elapsed_sec=10))
        second = early.proc
        assert second is not None and not first.is_alive()
        stop = threading.Event()
        stop.set()
        assert early.take(scan, seed, stop) is None
        assert not second.is_alive()
    finally:
        early.close()


def test_ready_result_survives_a_long_main_search():
    early, scan, seed = sample()
    ready(early, seed, seed)
    early.deadline = time.monotonic() - 30
    reader = early.reader
    assert early.take(scan, seed, threading.Event()) is seed
    reader.poll.assert_called_once_with(0)
    reader.recv.assert_called_once()


def test_expired_empty_pipe_does_not_block():
    early, scan, seed = sample()
    ready(early, seed, seed)
    early.deadline = time.monotonic() - 30
    reader = early.reader
    reader.poll.return_value = False
    assert early.take(scan, seed, threading.Event()) is None
    reader.recv.assert_not_called()


def test_multi_page_and_incomplete_results_do_not_start_workers():
    early, scan, seed = sample()
    early.enabled = True
    early.ready_at = 0
    early.offer(replace(seed, rolls=seed.rolls * 2))
    assert early.proc is None
    early.offer(replace(seed, unplaced=scan.items))
    assert early.proc is None
    early.offer(replace(seed, filler_indices=[1]))
    assert early.proc is None
