# -*- coding: utf-8 -*-
"""导出 150dpi TIFF：分块渲染、流式写入，单文件按 4GB 保守上限自动分段。"""
from __future__ import annotations

import io
import math
import os
from collections import OrderedDict
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
import tifffile
from PIL import Image, ImageCms, ImageOps

from .models import (
    DPI,
    ExportedFile,
    ExportResult,
    LayoutResult,
    Placement,
    RollLayout,
    SegmentInfo,
)

PX_PER_CM = DPI / 2.54
TILE = 512
MAX_FILE_BYTES = 3_900_000_000        # 4GB 以下保守值
CACHE_BUDGET_BYTES = 900 * 1024 * 1024
GAP_SEARCH_SLACK_CM = 300.0           # 分段切割点向前找空档的最大距离


class ExportCancelled(Exception):
    pass


class _ImageCache:
    def __init__(self, budget: int = CACHE_BUDGET_BYTES):
        self.budget = budget
        self.items: "OrderedDict[Tuple[str, bool], Image.Image]" = OrderedDict()
        self.bytes = 0

    def get(self, path: Path, rotated: bool) -> Image.Image:
        key = (str(path), rotated)
        im = self.items.get(key)
        if im is not None:
            self.items.move_to_end(key)
            return im

        im = Image.open(path)
        im = ImageOps.exif_transpose(im)
        if rotated:
            im = im.transpose(Image.Transpose.ROTATE_90)

        if im.mode == "RGB":
            pass
        elif im.mode == "CMYK" and im.info.get("icc_profile"):
            try:
                src = ImageCms.ImageCmsProfile(io.BytesIO(im.info["icc_profile"]))
                dst = ImageCms.createProfile("sRGB")
                im = ImageCms.profileToProfile(im, src, dst, outputMode="RGB")
            except Exception:  # noqa: BLE001
                im = im.convert("RGB")
        else:
            im = im.convert("RGB")

        size = im.width * im.height * 4
        self.items[key] = im
        self.bytes += size
        while self.bytes > self.budget and len(self.items) > 1:
            _, old = self.items.popitem(last=False)
            self.bytes -= old.width * old.height * 4
        return im


def _placement_px(p: Placement, Wpx: int) -> Tuple[int, int, int, int]:
    x0 = int(round(p.x_cm * PX_PER_CM))
    x1 = int(round((p.x_cm + p.w_cm) * PX_PER_CM))
    y0 = int(round(p.y_cm * PX_PER_CM))
    y1 = int(round((p.y_cm + p.h_cm) * PX_PER_CM))
    x0 = max(0, min(Wpx, x0))
    x1 = max(x0, min(Wpx, x1))
    return x0, y0, x1, y1


def _roll_used_rows(roll: RollLayout) -> int:
    if not roll.placements:
        return 0
    bottom = max(p.bottom_cm for p in roll.placements)
    return max(1, int(math.ceil(bottom * PX_PER_CM)))


def _find_gap_cut(roll: RollLayout, lo: int, hi: int) -> Optional[int]:
    """在 (lo, hi] 内从后向前找一个不压住任何图稿的横向切割行。"""
    intervals = []
    for p in roll.placements:
        _, y0, _, y1 = _placement_px(p, int(round(roll.width_cm * PX_PER_CM)))
        intervals.append((y0, y1))
    intervals.sort()
    merged = []
    for a, b in intervals:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    for r in range(hi, lo, -1):
        blocked = False
        for a, b in merged:
            if a < r < b:
                blocked = True
                break
            if a >= r:
                break
        if not blocked:
            return r
    return None


def _plan_segments(roll: RollLayout, used_rows: int, max_rows: int, avoid_cut: bool = False):
    segs: List[Tuple[int, int, bool]] = []
    start = 0
    while start < used_rows:
        remaining = used_rows - start
        if remaining <= max_rows:
            segs.append((start, used_rows, False))
            break
        limit = start + max_rows
        # 只在靠近上限的区域找空档，避免为了找空档把本段切得过短
        slack = int(min(GAP_SEARCH_SLACK_CM * PX_PER_CM, max_rows * 0.15))
        min_len = max(1, int(max_rows * 0.5))
        lo = start if avoid_cut else max(start + min_len, limit - slack)
        cut = _find_gap_cut(roll, lo, limit)
        if cut is not None and cut > start:
            segs.append((start, cut, False))
            start = cut
        else:
            if avoid_cut:
                raise ValueError("文件大小限制内无法避开图稿分段，请缩短页长或调整排版。")
            segs.append((start, limit, True))
            start = limit
    return segs


def _iter_tiles(roll: RollLayout, start_row: int, end_row: int, Wpx: int,
                cache: _ImageCache,
                progress: Optional[Callable[[int], None]],
                cancel: Optional[Callable[[], bool]]):
    height = end_row - start_row
    placements = []
    for p in roll.placements:
        x0, y0, x1, y1 = _placement_px(p, Wpx)
        if x1 > x0 and y1 > y0:
            placements.append((p, x0, y0, x1, y1))

    for band_start in range(start_row, end_row, TILE):
        if cancel and cancel():
            raise ExportCancelled()
        band_end = min(end_row, band_start + TILE)
        rows = band_end - band_start
        band = np.full((rows, Wpx, 3), 255, dtype=np.uint8)

        for p, x0, y0, x1, y1 in placements:
            if y1 <= band_start or y0 >= band_end:
                continue
            rs = max(y0, band_start)
            re = min(y1, band_end)
            if re <= rs:
                continue
            src = cache.get(p.item.path, p.rotated)
            sw, sh = src.size
            tw = x1 - x0
            ph = y1 - y0

            # 上下各多渲染 2 行，减少分块接缝
            margin = 2
            rs2 = max(y0, band_start - margin, rs - margin)
            re2 = min(y1, band_end + margin, re + margin)
            fy0 = (rs2 - y0) / ph
            fy1 = (re2 - y0) / ph
            th = re2 - rs2
            chunk = src.resize(
                (tw, th),
                Image.Resampling.LANCZOS,
                box=(0, fy0 * sh, sw, fy1 * sh),
            )
            arr = np.asarray(chunk)
            off = (rs - rs2)
            band[rs - band_start:re - band_start, x0:x1] = \
                arr[off:off + (re - rs), :, :]

        for x in range(0, Wpx, TILE):
            yield np.ascontiguousarray(band[:, x:x + TILE, :])

        if progress:
            progress(rows)


def export_layout(layout: LayoutResult, out_base: Path,
                  compression: str = "lzw",
                  max_file_bytes: int = MAX_FILE_BYTES,
                  progress: Optional[Callable[[float, str], None]] = None,
                  cancel: Optional[Callable[[], bool]] = None) -> ExportResult:
    """按卷导出 TIFF。out_base 可带或不带 .tif 后缀。"""
    out_base = Path(out_base)
    if out_base.suffix.lower() in (".tif", ".tiff"):
        out_base = out_base.with_suffix("")
    out_base.parent.mkdir(parents=True, exist_ok=True)

    width_px = int(round(layout.roll_width_cm * PX_PER_CM))
    row_bytes = width_px * 3
    max_rows = max(1, int((max_file_bytes - 2_000_000) // row_bytes))

    plans = []          # (roll, [(start,end,cut_through)], used_rows)
    total_rows = 0
    for roll in layout.rolls:
        if not roll.placements and not layout.page_mode:
            continue
        used_rows = (int(round(roll.max_length_cm * PX_PER_CM))
                     if layout.page_mode else _roll_used_rows(roll))
        segs = _plan_segments(roll, used_rows, max_rows, avoid_cut=layout.page_mode)
        plans.append((roll, segs, used_rows))
        total_rows += used_rows

    total_segments = sum(len(s[1]) for s in plans)
    if total_segments == 0:
        raise ValueError("没有可导出的图稿。")

    comp = None
    if compression in ("lzw", "LZW"):
        comp = "lzw"
    elif compression in ("deflate", "zip", "zlib", "ZIP"):
        comp = "zlib"

    cache = _ImageCache()
    files: List[ExportedFile] = []
    segments: List[SegmentInfo] = []
    warnings: List[str] = []
    done_rows = 0

    for roll, segs, used_rows in plans:
        for si, (s0, s1, cut_through) in enumerate(segs, start=1):
            if layout.page_mode:
                path = out_base.with_name("%s_第%d页-第%d段.tif" % (out_base.name, roll.index, si))
            elif total_segments == 1:
                path = out_base.with_name(out_base.name + ".tif")
            else:
                path = out_base.with_name(
                    "%s_卷%d-第%d段.tif" % (out_base.name, roll.index, si))

            desc = "AutoLayoutTool roll %d segment %d/%d 150dpi" % (
                roll.index, si, len(segs))
            height = s1 - s0

            def on_rows(rows_done, _s0=s0):
                nonlocal done_rows
                done_rows += rows_done
                if progress:
                    frac = done_rows / total_rows if total_rows else 1.0
                    progress(min(frac, 1.0),
                             "正在写入第 %d 卷 第 %d/%d 段（%d 行 / 共 %d 行）"
                             % (roll.index, si, len(segs), done_rows, total_rows))

            try:
                with tifffile.TiffWriter(str(path), bigtiff=False) as tif:
                    tif.write(
                        _iter_tiles(roll, s0, s1, width_px, cache, on_rows, cancel),
                        shape=(height, width_px, 3),
                        dtype=np.uint8,
                        tile=(TILE, TILE),
                        compression=comp,
                        photometric="rgb",
                        resolution=(DPI, DPI),
                        resolutionunit="INCH",
                        software="AutoLayoutTool 1.0",
                        description=desc,
                    )
            except ExportCancelled:
                try:
                    if path.exists():
                        os.remove(path)
                except OSError:
                    pass
                raise
            except Exception:
                try:
                    if path.exists():
                        os.remove(path)
                except OSError:
                    pass
                raise

            size_bytes = path.stat().st_size
            files.append(ExportedFile(
                path=path, roll_index=roll.index, segment_index=si,
                segment_count=len(segs), width_px=width_px, height_px=height,
                size_bytes=size_bytes, cut_through_image=cut_through,
            ))
            segments.append(SegmentInfo(
                roll_index=roll.index, segment_index=si, segment_count=len(segs),
                start_row=s0, end_row=s1, cut_through_image=cut_through,
            ))
            if cut_through:
                warnings.append(
                    "第 %d 卷第 %d 段因 4GB 上限在图中切开（第 %.1f cm 处），"
                    "该处图稿会被分成两段打印，请留意拼接"
                    % (roll.index, si, s1 / PX_PER_CM))
            if size_bytes >= max_file_bytes:
                warnings.append("第 %d 卷第 %d 段文件接近上限：%.2f GB"
                                % (roll.index, si, size_bytes / 1e9))

            if progress:
                progress(min(done_rows / total_rows if total_rows else 1.0, 1.0),
                         "已完成第 %d 卷第 %d 段" % (roll.index, si))

    return ExportResult(files=files, segments=segments, warnings=warnings)
