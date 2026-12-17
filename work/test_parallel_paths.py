from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.strip_search import refine_paths
from app.models import ImageItem, Placement, RollLayout
import time, threading


def test_paths():
    items = [
        ImageItem(i, Path(str(i)), str(i), 1, 1, 150, 150, "RGB", 4, 4) for i in [1, 2]
    ]
    pages = [
        RollLayout(i.index, 10, 10, [Placement(i, 0, 0, 4, 4, False)], [], 4)
        for i in items
    ]
    stop = threading.Event()
    assert refine_paths(pages, 10, 10, 0.3, stop, time.monotonic() - 1) is pages
    out = refine_paths(pages, 10, 10, 0.3, stop, time.monotonic() + 1)
    assert len(out) == 1 and len(out[0].placements) == 2
    assert len(pages) == 2 and len(pages[0].placements) == 1


def test_page_count_gate(monkeypatch):
    from types import SimpleNamespace
    from app import parallel_pack as pp, strip_search
    import multiprocessing

    calls = []
    ctx = multiprocessing.get_context("spawn")

    def launch(target, args):
        calls.append(target)

        def unavailable():
            raise OSError("no worker")

        return SimpleNamespace(start=unavailable)

    monkeypatch.setattr(ctx, "Process", launch)
    monkeypatch.setattr(strip_search, "polish_page_result", lambda r, *args: r)
    for count in (2, 3):
        calls.clear()
        result = SimpleNamespace(
            page_mode=True,
            single_roll=False,
            pattern_source=None,
            unplaced=[],
            filler_indices=[],
            roll_length_cm=2950,
            rolls=[SimpleNamespace(placements=[])] * count,
        )
        assert pp.polish_competing(None, result, threading.Event()) is result
        assert calls == (
            [pp._edge_polish_worker, pp._paths_worker]
            if count == 2
            else [pp._edge_polish_worker]
        )
