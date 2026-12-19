"""Check every incremental height against a full skyline rebuild."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.strip_search import _HeightCache, _strip_height


def test_changed_order_and_moving_page_boundary():
    rng = random.Random(470)
    width = 14440
    def make_piece(i):
        w = rng.randrange(1, width+1)
        return i, w, rng.randrange(1, 20000), rng.randrange(width-w+1), False
    seq = [make_piece(i) for i in range(120)]
    left, right = _HeightCache(width), _HeightCache(width)
    for _ in range(2500):
        trial = seq.copy()
        i,j = rng.sample(range(len(seq)), 2)
        if rng.randrange(2):
            trial[i],trial[j] = trial[j],trial[i]
        else:
            trial[i] = make_piece(i)
        cut = rng.randrange(len(seq)+1)
        for cache, part in ((left, trial[:cut]), (right, trial[cut:])):
            assert cache(part) == _strip_height(part, width)
            assert cache(part) == _strip_height(part, width)
        if rng.randrange(2):
            seq = trial
