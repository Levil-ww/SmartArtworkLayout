from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from app import strip_search as ss


def test_deduplicate_same_sorted_group_preserving_random_path():
    # Identical sizes, distinct identities and rotation flags.
    seq = [(i,10,10,0,bool(i%2)) for i in range(6)]
    with patch.object(ss, '_insert_column', return_value=None) as insert:
        result=ss._rebuild_blocks(seq,10,800,31,lambda:False,True)
        assert result == seq
        # All 800 removals can be attempted, but most contiguous ones repeat.
        assert 0 < insert.call_count < 600


def test_no_reuse_when_layout_changes():
    seq=[(i,5,5,0,False) for i in range(8)]
    result=ss._rebuild_blocks(seq,10,800,31,lambda:False)
    assert sorted(p[0] for p in result) == list(range(8))
    assert ss._strip_height(result,10)==20
