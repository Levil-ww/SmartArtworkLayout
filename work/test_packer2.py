# -*- coding: utf-8 -*-
"""多卷、超尺寸未排、张数核对等排布边界测试（不读图片文件）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from app.models import ImageItem, ScanResult
from app.packer import build_layout


def mk(idx, w, h, name=None):
    return ImageItem(
        index=idx, path=Path("dummy_%d.jpg" % idx),
        filename=name or ("%02d-测试-%gx%g.jpg" % (idx, w, h)),
        width_px=int(w * 59.055), height_px=int(h * 59.055),
        dpi_x=150, dpi_y=150, mode="RGB",
        actual_w_cm=w, actual_h_cm=h, named_w_cm=w - 1, named_h_cm=h - 1,
    )


def run(items, expected=None, W=144, L=3000):
    scan = ScanResult(folder=Path("dummy"), items=items, expected_count=expected,
                      folder_note="")
    layout = build_layout(scan, W, L, 0.3)
    for r in layout.rolls:
        print("  卷%d: %d 张 用布 %.1fcm 利用率 %.1f%%"
              % (r.index, len(r.placements), r.used_length_cm,
                 r.utilization_used * 100))
    print("  未排:", [i.filename for i in layout.unplaced])
    print("  张数不一致:", layout.count_mismatch, " 建议数:", len(layout.suggestions))
    return layout


print("场景A：1 张超过卷宽 + 5 张大图")
items = [mk(1, 200, 200)] + [mk(i, 143, 1400) for i in range(2, 7)]
la = run(items, expected=6)
assert [i.index for i in la.unplaced] == [1], la.unplaced
assert len(la.rolls) == 3
assert la.count_mismatch is True
assert any("单图过大" in w for w in la.warnings)

print("场景B：8 张 143x1400，卷长 3000 只能放 2 张/卷 → 4 卷")
lb = run([mk(i, 143, 1400) for i in range(1, 9)], expected=8)
assert len(lb.rolls) == 4, len(lb.rolls)
assert lb.packed_count == 8
assert not lb.count_mismatch

print("场景C：1 张 143.5x2999 单独一卷，利用率接近 100%")
lc = run([mk(1, 143.5, 2999)], expected=1)
assert len(lc.rolls) == 1
assert lc.rolls[0].utilization_used > 0.99

print("场景D：162 卷宽、40m 卷长，20 张 160x190")
ld = run([mk(i, 160, 190) for i in range(1, 21)], expected=20, W=162, L=4000)
assert ld.packed_count == 20

print("OK")
