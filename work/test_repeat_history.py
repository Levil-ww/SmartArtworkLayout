"""A repeated job must not regress or display an invalid historical preview."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
import sys
import json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app import layout_history as hist
from app.early_polish import HistoryPolish
from app.models import ImageItem, ScanResult, Placement, RollLayout, LayoutResult


def sample():
    items = [ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, 'RGB', 6, 6)
             for i in (1, 2)]
    scan = ScanResult(Path('.'), items, 2, '')
    rolls = [RollLayout(i.index, 10, 10, [Placement(i, 0, 2, 6, 6, False)], [], 8)
             for i in items]
    return scan, LayoutResult(scan.folder, items, rolls, [], [], [], 2, page_mode=True,
                              roll_width_cm=10, roll_length_cm=10, gap_cm=.3, elapsed_sec=234)


def test_history_is_read_only_and_bad_geometry_cannot_win(tmp_path, monkeypatch):
    from app import skeleton_cluster
    monkeypatch.setattr(skeleton_cluster, 'refresh_auto_patterns', lambda: None)
    scan, result = sample()
    path = tmp_path / 'order.json'
    path.write_text(json.dumps(hist._encode(result)), encoding='utf8')
    before = path.read_bytes()
    assert hist.load_complete(scan,'order',10,10,.3,tmp_path).rolls == result.rolls
    assert hist.load_complete(scan,'order',10,10,.4,tmp_path) is None
    assert path.read_bytes() == before
    bad = replace(result, rolls=[result.rolls[0]])
    path.write_text(json.dumps(hist._encode(bad)), encoding='utf8')
    assert hist.load_complete(scan,'order',10,10,.3,tmp_path) is None
    assert hist.choose_and_save(scan,result,'order',tmp_path).rolls == result.rolls


def test_warm_search_only_accepts_complete_improvements():
    scan, old = sample()
    job = HistoryPolish(None)
    assert job.compare(scan, old) is old
    reader = job.reader = Mock()
    reader.poll.return_value = False
    assert job.compare(scan,old) is old
    reader.recv.assert_not_called()
    reader.poll.return_value = True
    reader.recv.return_value = replace(old, rolls=old.rolls[:1])
    assert job.compare(scan,old) is old
    tail = old.rolls[-1]
    better = replace(tail, placements=[replace(tail.placements[0],y_cm=0)],
                     max_length_cm=6, used_length_cm=6)
    reader.recv.return_value = replace(old,rolls=[old.rolls[0],better],elapsed_sec=10)
    winner = job.compare(scan,old)
    assert winner.total_used_length_cm == 14 and winner.elapsed_sec == 234
    reader.recv.return_value = old
    assert job.compare(scan,winner) is winner
    reader.recv.side_effect = EOFError
    assert job.compare(scan,winner) is winner
    job.close()
    reader.close.assert_called_once()


def test_round_trip_preserves_free_rectangles():
    scan, layout = sample()
    layout.rolls[0].free_rects_cm = [(6.5, 0, 3.5, 10)]
    assert hist._decode(json.loads(json.dumps(hist._encode(layout))), scan).rolls == layout.rolls
