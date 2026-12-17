from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.hybrid_groups import stacks


def test_two_columns():
    dims = [(150, 30), (30, 150)] + [(40, 30)] * 5
    rows = list(stacks(dims, 100, 200, 0, 2))
    assert len(rows) == 1
    loss, row = rows[0]
    assert loss == 0 and len(row) == 7
    assert [p[3] for p in row] == [0, 30, 60, 60, 60, 60, 60]
    assert not list(stacks(dims, 100, 200, 1, 2))


def test_rebuild_across_cut():
    from app.hybrid_groups import rebuild

    dims = [(30, 150)] * 2 + [(40, 30)] * 5
    pieces = [(object(), w, h, 0, False) for w, h in dims]
    pair = [pieces[:2], pieces[2:]]
    assert rebuild(pair, 100, 200, 0, lambda: True) is pair
    out = rebuild(pair, 100, 200, 0, lambda: False)
    assert len(out) == 1 and len(out[0]) == 7
    assert {p[0] for p in out[0]} == {p[0] for p in pieces}


def test_optional_path_keeps_gap_and_rotation():
    from app.models import ImageItem, Placement, RollLayout
    from app.strip_search import escape_plateau
    import threading

    dims = [(149, 29)] * 2 + [(39, 29)] * 5
    items = [
        ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", w, h)
        for i, (w, h) in enumerate(dims)
    ]
    front = [Placement(items[i], i * 30, 0, 29, 149, True) for i in range(2)]
    tail = [Placement(items[i + 2], 0, i * 30, 39, 29, False) for i in range(5)]
    pages = [
        RollLayout(1, 99, 199, front, [], 149),
        RollLayout(2, 99, 199, tail, [], 149),
    ]
    stop = threading.Event()
    result = escape_plateau(pages, 99, 199, 1, stop, cycles=0, try_stacks=True)
    assert len(result) == 1
    assert sorted(p.item.index for p in result[0].placements) == list(range(7))
    assert all(p.rotated == (p.item.index < 2) for p in result[0].placements)
    assert len(escape_plateau(pages, 99, 199, 1, stop, cycles=0)) == 2
