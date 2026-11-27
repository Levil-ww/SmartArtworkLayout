# -*- coding: utf-8 -*-
"""端到端测试：扫描 -> 排布 -> 校验 -> 导出 TIFF -> 回读。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs" / "源码"))

from PIL import Image
import tifffile

from app.exporter import export_layout
from app.packer import build_layout
from app.report import write_report
from app.scanner import scan_folder

BASE = Path(__file__).resolve().parent
BATCH = BASE / "test_batch" / "测试批次-9张"
OUTDIR = BASE / "out"
OUTDIR.mkdir(exist_ok=True)


def validate(layout, gap_cm):
    problems = []
    for roll in layout.rolls:
        ps = roll.placements
        for i in range(len(ps)):
            a = ps[i]
            if a.x_cm < -1e-6 or a.y_cm < -1e-6:
                problems.append("越界(负坐标) #%d" % a.item.index)
            if a.right_cm > roll.width_cm + 0.011:
                problems.append("超出卷宽 #%d %.2f>%.2f" % (a.item.index, a.right_cm, roll.width_cm))
            if a.bottom_cm > roll.max_length_cm + 0.011:
                problems.append("超出卷长 #%d" % a.item.index)
            for j in range(i + 1, len(ps)):
                b = ps[j]
                sep_x = max(a.x_cm, b.x_cm) - min(a.right_cm, b.right_cm)
                sep_y = max(a.y_cm, b.y_cm) - min(a.bottom_cm, b.bottom_cm)
                if sep_x <= 0 and sep_y <= 0:
                    problems.append("重叠 #%d/#%d" % (a.item.index, b.item.index))
                elif sep_x <= 0:
                    if sep_y < gap_cm - 0.011:
                        problems.append("纵向间距不足 #%d/#%d %.2fmm"
                                        % (a.item.index, b.item.index, sep_y * 10))
                elif sep_y <= 0:
                    if sep_x < gap_cm - 0.011:
                        problems.append("横向间距不足 #%d/#%d %.2fmm"
                                        % (a.item.index, b.item.index, sep_x * 10))
    return problems


def main():
    scan = scan_folder(BATCH)
    print("扫描：%d 张，标注 %s" % (len(scan.items), scan.expected_count))
    for it in scan.items:
        print("  #%d %-24s 实际 %.2f×%.2f  命名 %s  DPI %.0f  %s"
              % (it.index, it.filename[:24], it.actual_w_cm, it.actual_h_cm,
                 it.named_text, it.dpi_x,
                 "尺寸异常" if it.mismatch else ""))
    for w in scan.warnings:
        print("  [warn]", w)

    t0 = time.time()
    layout = build_layout(scan, 144, 3000, 0.3)
    print("\n排布 %.2fs，%d 卷，综合利用率 %.1f%%"
          % (time.time() - t0, len(layout.rolls), layout.overall_utilization * 100))
    for r in layout.rolls:
        print("  卷%d: %d张 用布 %.1fcm 已用 %.1f%% 整卷 %.1f%%"
              % (r.index, len(r.placements), r.used_length_cm,
                 r.utilization_used * 100, r.utilization_full * 100))
    print("  未排:", [i.filename for i in layout.unplaced])
    print("  建议:", [s.text for s in layout.suggestions[:3]])
    problems = validate(layout, 0.3)
    print("  布局校验：", "通过" if not problems else problems[:5])

    out_base = OUTDIR / "测试批次_排版.tif"
    for old in OUTDIR.glob("测试批次_排版*"):
        old.unlink()
    print("\n开始导出（测试用 80MB 上限强制分段）…")
    t0 = time.time()
    last = [0]

    def prog(frac, msg):
        if frac - last[0] >= 0.2 or frac >= 1.0:
            last[0] = frac
            print("  %.0f%% %s" % (frac * 100, msg))

    res = export_layout(layout, out_base, compression="lzw",
                        max_file_bytes=400 * 1000 * 1000, progress=prog)
    print("导出 %.1fs，%d 个文件" % (time.time() - t0, len(res.files)))
    for f in res.files:
        print("  %s  %d×%d  %.1fMB  cut=%s"
              % (f.path.name, f.width_px, f.height_px, f.size_bytes / 1e6,
                 f.cut_through_image))
        with tifffile.TiffFile(f.path) as t:
            page = t.pages[0]
            print("     回读 %s dpi=%s comp=%s tile=%s"
                  % (page.shape, page.tags.get("XResolution").value,
                     page.compression, (page.tilelength, page.tilewidth)))
        if f is res.files[0]:
            im = Image.open(f.path)
            print("     PIL 读取 dpi=%s size=%s" % (im.info.get("dpi"), im.size))
            thumb = im.resize((im.width // 8, im.height // 8), Image.LANCZOS)
            thumb.save(OUTDIR / "导出首段缩略图.png")
            print("     缩略图", thumb.size)

    write_report(layout, OUTDIR / "测试批次_排版报表.txt", scan, res)
    print("报表已写入", OUTDIR / "测试批次_排版报表.txt")
    print("导出告警:", res.warnings)


if __name__ == "__main__":
    main()
