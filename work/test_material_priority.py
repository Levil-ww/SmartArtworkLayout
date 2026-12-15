from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from app import pages, packer
from app.models import ImageItem,Placement,RollLayout

def rect(i,x,y,w,h):
    item=ImageItem(i,Path("demo"),str(i),100,100,150,150,"RGB",w,h)
    return Placement(item,x,y,w,h,False)

def test_rejected_band_advances(monkeypatch):
    rolls=[RollLayout(1,100,100,[rect(1,0,0,100,75)],[],75),
           RollLayout(2,100,100,[rect(2,0,0,70,70),rect(3,71,0,20,20)],[],70)]
    original=packer._pack_roll_fast
    calls=[]
    def guarded(*args):
        calls.append(1)
        assert len(calls)==1
        return original(*args)
    monkeypatch.setattr(packer,"_pack_roll_fast",guarded)
    assert pages._fill_band_from_tail(rolls,100,100,.3)==rolls
    assert calls==[1]

def test_shorter_tail_wins_even_if_first_page_grows():
    def pair(a,b):
        return [RollLayout(i,100,100,[rect(i,0,0,80,h)],[],h)
                for i,h in enumerate((a,b),1)]
    assert pages._fixed_page_key(pair(99,40),100)<pages._fixed_page_key(pair(80,50),100)

def test_width_pairs_respect_gap():
    rs=[packer._ItemRect(rect(i,0,0,w,120).item,w*100,12000)
        for i,w in enumerate([55,44,52,47],1)]
    result=packer._pack_dynamic_once(rs,10000,30000,100,"pair",None,1)
    assert not result.unplaced and result.used_height<=24300
    assert packer._layout_is_valid(result,10000,30000,100)

def test_strip_search_eliminates_unnecessary_page():
    from app.strip_search import improve
    rolls=[RollLayout(i,100,100,[rect(i,0,0,49,80)],[],80) for i in (1,2)]
    result=improve(rolls,100,100,1,1000)
    assert len(result)==1 and len(result[0].placements)==2
    a,b=sorted(result[0].placements,key=lambda p:p.x_cm)
    assert a.right_cm+1<=b.x_cm or a.bottom_cm+1<=b.y_cm or b.bottom_cm+1<=a.y_cm

def test_strip_search_keeps_exact_full_pages():
    from app.strip_search import improve
    rolls=[RollLayout(i,100,100,[rect(i,0,0,100,100)],[],100) for i in (1,2)]
    assert improve(rolls,100,100,1,100) is rolls

def test_strip_search_three_pages_and_expired_deadline():
    from app.strip_search import improve
    rolls=[RollLayout(i,100,100,[rect(i,0,0,49,h)],[],h)
           for i,h in enumerate((80,80,20),1)]
    result=improve(rolls,100,100,1,1000)
    assert len(result)==2
    assert sorted(p.item.index for r in result for p in r.placements)==[1,2,3]
    assert improve(rolls,100,100,1,1000,deadline=0) is rolls

def test_cut_refinement_moves_tail_into_spare_width():
    from app.strip_search import refine_cut
    pages = [RollLayout(1,100,100,[rect(1,0,0,49,90)],[],90),
             RollLayout(2,100,100,[rect(2,0,0,49,90),rect(3,50,0,49,30)],[],90)]
    result = refine_cut(pages,100,100,1,2500)
    assert result[-1].used_length_cm == 30
    assert sorted(p.item.index for page in result for p in page.placements)==[1,2,3]
    assert refine_cut(pages,100,100,1,2500,deadline=0) is pages

def test_single_page_gets_strip_search(monkeypatch):
    from app import strip_search, layout_templates, skeleton_patterns
    from app.models import ScanResult
    calls=[]
    def observe(rolls, width, length, gap, steps, deadline):
        calls.append((len(rolls),steps))
        return rolls
    monkeypatch.setattr(strip_search,"improve",observe)
    monkeypatch.setattr(layout_templates,"best_template_pages",lambda *a,**k:None)
    monkeypatch.setattr(skeleton_patterns,"best_pattern_match",lambda *a,**k:None)
    scan=ScanResult(Path("."),[rect(i,0,0,30,40).item for i in range(4)],None,"")
    result=pages.build_fixed_pages(scan,100,300,1,budget_sec=2)
    assert len(result.rolls)==1 and calls==[(1,20000)]

def test_reverse_search_preserves_original_when_no_gain():
    from app.strip_search import reverse_refine
    rolls=[RollLayout(i,100,100,[rect(i,0,0,100,100)],[],100) for i in (1,2)]
    assert reverse_refine(rolls,100,100,1,100) is rolls
    assert all(p.x_cm==p.y_cm==0 for r in rolls for p in r.placements)

def test_column_reinsert_respects_both_neighbors():
    from app.strip_search import _insert_column
    seq=[(1,60,50,0,False),(2,60,50,40,False)]
    assert _insert_column(seq,(3,41,101,0,False),100,100) is None
    fitted=_insert_column(seq,(3,40,50,0,False),100,100)
    from app.strip_search import _drop
    assert len(fitted)==3 and _drop(fitted,100)[0]==100

def test_column_search_shortens_single_page_without_mutating_input():
    from app.strip_search import refine_columns
    rolls=[RollLayout(1,100,200,[rect(1,0,0,49,80),rect(2,0,81,49,80)],[],161)]
    assert refine_columns(rolls,100,200,1,deadline=0) is rolls
    result=refine_columns(rolls,100,200,1)
    assert result[0].used_length_cm==80 and rolls[0].used_length_cm==161
    assert sorted(p.item.index for p in result[0].placements)==[1,2]
