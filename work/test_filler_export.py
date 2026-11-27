import sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'outputs' / '源码'))
import numpy as np
import tifffile
from PIL import Image
from app.models import ImageItem, Placement, RollLayout, LayoutResult, PX_PER_CM
from app.packer import add_fillers
from app.exporter import export_layout
with tempfile.TemporaryDirectory() as d:
    d=Path(d)
    Image.new('RGB',(354,590),(255,0,0)).save(d/'original.png',dpi=(150,150))
    Image.new('RGB',(177,295),(0,0,255)).save(d/'filler.png',dpi=(150,150))
    a=ImageItem(1,d/'original.png','original.png',354,590,150,150,'RGB',6,10)
    b=ImageItem(2,d/'filler.png','filler.png',177,295,150,150,'RGB',3,5)
    roll=RollLayout(1,10,20,[Placement(a,0,0,6,10,False)],used_length_cm=10)
    base=LayoutResult(d,[a],[roll],[],[],[],None,roll_width_cm=10,roll_length_cm=20,gap_cm=0.3)
    layout=add_fillers(base,[b])
    assert layout.filler_packed_count == 1
    result=export_layout(layout,d/'export',compression='none')
    arr=tifffile.imread(result.files[0].path)
    for p in layout.rolls[0].placements:
        x=int((p.x_cm+p.w_cm/2)*PX_PER_CM); y=int((p.y_cm+p.h_cm/2)*PX_PER_CM)
        color=arr[y,x]
        assert (color[0]>240 and color[2]<10) if p.item.index==1 else (color[2]>240 and color[0]<10)
print('TIFF original and filler verified')
