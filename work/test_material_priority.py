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

def test_width_sensitive_starts():
    for mode in ("balance", "bridge", "bottom"):
        rs = [packer._ItemRect(rect(i,0,0,w,180).item,w,18000)
              for i,w in enumerate((7200,7180),1)]
        for width in (14400,14410,16200,16250):
            result = packer._pack_dynamic_once(rs,width,40000,30,mode)
            assert not result.unplaced and packer._layout_is_valid(result,width,40000,30)
            assert result.used_height == (36030 if width==14400 else 18000)

def test_multi_start_retains_more_expensive_seed_until_polished():
    def plan(h):
        return [RollLayout(1,100,200,[rect(1,0,h-90,40,90)],[],h)]
    def polish(seed):
        return plan({100:98,105:91}[seed[0].used_length_cm])
    assert pages._polish_starts([plan(100),plan(105)],200,polish,None)[0].used_length_cm==91

def test_multi_start_skips_duplicates_and_respects_deadline():
    seed=[RollLayout(1,100,200,[rect(1,0,0,40,100)],[],100)]
    seen=[]
    def polish(s):
        seen.append(s)
        return s
    assert pages._polish_starts([seed,seed],200,polish,None)==seed
    assert len(seen)==1
    assert pages._polish_starts([seed],200,polish,0)==seed
    assert len(seen)==1

def test_multi_start_rejects_lost_or_resized_artwork():
    seed=[RollLayout(1,100,200,[rect(1,0,0,40,100),rect(2,50,0,40,80)],[],100)]
    for bad in ([],[rect(2,50,0,40,80)],[rect(1,0,0,40,50),rect(2,50,0,40,80)]):
        def polish(s):
            return [RollLayout(1,100,200,bad,[],80)]
        assert pages._polish_starts([seed],200,polish,None) is seed

def test_block_search_rebuilds_stack_and_keeps_all_items():
    from app.strip_search import refine_blocks
    original=[RollLayout(1,100,300,[rect(i,0,(i-1)*61,49,60) for i in range(1,5)],[],243)]
    result=refine_blocks(original,100,300,1,rounds=1)
    assert result[0].used_length_cm<243
    assert sorted(p.item.index for p in result[0].placements)==[1,2,3,4]
    assert original[0].used_length_cm==243
    assert refine_blocks(original,100,300,1,deadline=0) is original

def test_block_search_keeps_full_width_pages():
    from app.strip_search import refine_blocks
    original=[RollLayout(i,100,100,[rect(i,0,0,100,100)],[],100) for i in (1,2)]
    assert refine_blocks(original,100,100,1,rounds=1) is original

def test_wide_block_pass_preserves_incumbent_and_deadline():
    from app.strip_search import refine_blocks
    rolls = [RollLayout(1,100,500,[rect(i,0,(i-1)*61,49,60) for i in range(1,9)],[],487)]
    assert refine_blocks(rolls,100,500,1,rounds=1,wide=True,deadline=0) is rolls
    result = refine_blocks(rolls,100,500,1,rounds=1,wide=True)
    assert result[0].used_length_cm < 487
    assert sorted(p.item.index for p in result[0].placements) == list(range(1,9))
    assert rolls[0].used_length_cm == 487

def test_gap_weights_prioritize_sparse_band():
    from app.strip_search import _gap_weights
    seq=[(1,100,60,0,False),(2,30,60,0,False)]
    assert _gap_weights(seq,100)==[0,4200]

def test_history_multi_page_polish_saves_only_shorter(monkeypatch):
    import threading
    from app import ui
    from app.models import LayoutResult, ScanResult
    rolls=[RollLayout(1,100,100,[rect(1,0,0,49,80)],[],80),
           RollLayout(2,100,80,[rect(2,0,0,49,80)],[],80)]
    items=[r.placements[0].item for r in rolls]
    scan=ScanResult(Path('.'),items,None,'')
    result=LayoutResult(Path('.'),items,rolls,[],[],[],None,roll_width_cm=100,
                        roll_length_cm=100,gap_cm=1,page_mode=True)
    saved=[]
    def save(scan, candidate, key):
        saved.append(key)
        return candidate
    monkeypatch.setattr(ui,'choose_and_save',save)
    event=threading.Event()
    def run():
        return ui._polish_final(scan,result,1,event,lambda _:None,'abc')
    event.set()
    assert run() is result and not saved
    event.clear()
    result.pattern_source='manual'
    assert run() is result and not saved
    result.pattern_source=''
    out=run()
    assert len(out.rolls)==1 and out.rolls[0].max_length_cm==out.rolls[0].used_length_cm<=100 and saved==['abc']
    assert len(result.rolls)==2 and out.packed_count==2

def test_stalled_history_advances_search_without_replacing_layout(tmp_path, monkeypatch):
    import threading
    from app import strip_search, skeleton_cluster
    from app.models import ScanResult, LayoutResult
    from app.layout_history import choose_and_save
    rolls=[RollLayout(i,100,100,[rect(i,0,0,100,100)],[],100) for i in (1,2)]
    items=[r.placements[0].item for r in rolls]
    scan=ScanResult(tmp_path,items,None,'')
    original=LayoutResult(tmp_path,items,rolls,[],[],[],None,roll_width_cm=100,
                          roll_length_cm=100,gap_cm=1,page_mode=True)
    seeds=[]
    def unchanged(pages,*args,**kwargs):
        seeds.append((kwargs['wide'],kwargs['seed_offset']))
        return pages
    monkeypatch.setattr(strip_search,'refine_blocks',unchanged)
    refresh=[]
    monkeypatch.setattr(skeleton_cluster,'refresh_auto_patterns',lambda:refresh.append(1))
    def save(r):
        return choose_and_save(scan,r,'same',tmp_path)
    save(original)
    for _ in range(2):
        save(strip_search.polish_page_result(save(original),threading.Event()))
    assert len(set(seeds))==6
    assert save(original).rolls==rolls and refresh==[1]

def test_plateau_search_never_replaces_tied_result():
    from app.strip_search import escape_plateau
    import threading
    rolls=[RollLayout(i,100,100,[rect(i,0,0,100,100)],[],100) for i in (1,2)]
    stop=threading.Event()
    assert escape_plateau(rolls,100,100,1,stop,cycles=1) is rolls
    stop.set()
    assert escape_plateau(rolls,100,100,1,stop) is rolls

def test_plateau_can_eliminate_tail_page():
    from app.strip_search import escape_plateau
    import threading
    rolls=[RollLayout(i,100,100,[rect(i,0,0,49,80)],[],80) for i in (1,2)]
    out=escape_plateau(rolls,100,100,1,threading.Event(),cycles=1)
    assert len(out)==1 and len(out[0].placements)==2
    assert len(rolls)==2

def test_height_only_matches_full_profile_for_edge_contacts_and_random_orders():
    import random
    from app.strip_search import _strip_height, _drop
    rng=random.Random(869)
    for width in [14430,14440,16230,16280]:
        for n in range(70):
            seq=[]
            for i in range(n):
                w=rng.randint(1,width)
                x=rng.choice([0,width-w,rng.randrange(width-w+1)])
                seq.append((i,w,rng.randint(1,30000),x,False))
            assert _strip_height(seq,width)==_drop(seq,width,profiles=[])[0]
