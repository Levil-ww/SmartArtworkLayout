# -*- coding: utf-8 -*-
"""导出 150dpi TIFF：分块渲染、流式写入，按实际文件大小判断是否需要分段。"""
from __future__ import annotations

import io
import math
import os
from collections import OrderedDict
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

import imagecodecs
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

from .scanner import file_sha256

PX_PER_CM = DPI / 2.54
BAND_ROWS = 512
ROWS_PER_STRIP = 128
MAX_FILE_BYTES = 3_900_000_000        # 4GB 以下保守值
CACHE_BUDGET_BYTES = 900 * 1024 * 1024
GAP_SEARCH_SLACK_CM = 300.0           # 分段切割点向前找空档的最大距离


class ExportCancelled(Exception):
    pass


def image_to_srgb(im: Image.Image) -> Image.Image:
    profile = im.info.get("icc_profile")
    rgba = im.convert("RGBA") if ("A" in im.getbands() or "transparency" in im.info) else None
    color = rgba.convert("RGB") if rgba is not None else im
    if profile:
        try:
            color = ImageCms.profileToProfile(color, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                                              ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception as exc:
            raise ValueError("图稿的 ICC 色彩配置无效或不兼容，请检查原图") from exc
    else:
        color = color.convert("RGB")
    if rgba is not None:
        background = Image.new("RGB", rgba.size, "white")
        background.paste(color, mask=rgba.getchannel("A"))
        return background
    return color


class _ImageCache:
    def __init__(self, budget: int = CACHE_BUDGET_BYTES, expected=None):
        self.budget = budget
        self.expected = expected or {}
        self.items: "OrderedDict[Tuple[str, bool], Image.Image]" = OrderedDict()
        self.bytes = 0

    def get(self, path: Path, rotated: bool) -> Image.Image:
        key = (str(path), rotated)
        im = self.items.get(key)
        if im is not None:
            self.items.move_to_end(key)
            return im

        expected = self.expected.get(str(path))
        if expected and file_sha256(path) != expected:
            raise ValueError("图稿已变化，请重新选择并排版：%s" % path)
        im = Image.open(path)
        im = ImageOps.exif_transpose(im)
        if rotated:
            im = im.transpose(Image.Transpose.ROTATE_90)

        im = image_to_srgb(im)
        if expected and file_sha256(path) != expected:
            raise ValueError("读取图稿时文件发生变化：%s" % path)

        size = im.width * im.height * 4
        self.items[key] = im
        self.bytes += size
        while self.bytes > self.budget and len(self.items) > 1:
            _, old = self.items.popitem(last=False)
            self.bytes -= old.width * old.height * 4
        return im


def _placement_px(p: Placement, Wpx: int) -> Tuple[int, int, int, int]:
    """placement 坐标转画布像素。

    宽/高像素数必须直接 round(p.w_cm/h_cm * PX_PER_CM)，不能通过
    round((x_cm + w_cm) * PX) - round(x_cm * PX) 两段相减得到——后者
    两次 round 的累积误差可让 tw/th 各自多 1-2 像素，造成非等比变形。
    例如 p.w_cm=51.00 时：round(143.77*PX) - round(92.77*PX) = 3011，
    但 round(51.00*PX) = 3012，差 1 像素就足以导致变形。
    """
    x0 = int(round(p.x_cm * PX_PER_CM))
    y0 = int(round(p.y_cm * PX_PER_CM))
    tw = int(round(p.w_cm * PX_PER_CM))
    th = int(round(p.h_cm * PX_PER_CM))
    x0 = max(0, min(Wpx - tw, x0))
    y0 = max(0, y0)
    x1 = x0 + tw
    y1 = y0 + th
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


def _cover_box(sw: int, sh: int, w_cm: float, h_cm: float) -> Tuple[float, float, float, float]:
    """在源图里取一块与放置格子同纵横比的居中区域。

    用于手动修正过尺寸的图稿：把这块区域等比缩放到格子大小，
    等价于「等比缩放 + 居中裁切」，既不会拉伸变形，也不改动颜色。
    """
    target = (w_cm / h_cm) if h_cm > 0 else 1.0
    source = (sw / sh) if sh > 0 else 1.0
    if source > target:            # 源图更宽：裁左右，高度留满
        crop_h = float(sh)
        crop_w = sh * target
    else:                          # 源图更高：裁上下，宽度留满
        crop_w = float(sw)
        crop_h = sw / target
    crop_w = max(1.0, min(crop_w, float(sw)))
    crop_h = max(1.0, min(crop_h, float(sh)))
    return ((sw - crop_w) / 2.0, (sh - crop_h) / 2.0, crop_w, crop_h)


def _render_band(placements, band_start: int, band_end: int, Wpx: int,
                 cache: _ImageCache) -> "np.ndarray":
    """渲染 [band_start, band_end) 这一横带（白底 + 图稿块）。"""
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
        # 手动修正过尺寸的图稿：先按格子纵横比居中裁切源图，再等比缩放到格子，
        # 避免把图稿非等比拉伸（变形）。
        if p.item.size_override:
            bx, by, bw, bh = _cover_box(sw, sh, p.w_cm, p.h_cm)
        else:
            bx, by, bw, bh = 0.0, 0.0, float(sw), float(sh)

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
            box=(bx, min(by + fy0 * bh, sh), bx + bw, min(by + fy1 * bh, sh)),
        )
        arr = np.asarray(chunk)
        off = (rs - rs2)
        band[rs - band_start:re - band_start, x0:x1] = \
            arr[off:off + (re - rs), :, :]
    return band


def _band_placements(roll: RollLayout, Wpx: int):
    placements = []
    for p in roll.placements:
        x0, y0, x1, y1 = _placement_px(p, Wpx)
        if x1 > x0 and y1 > y0:
            placements.append((p, x0, y0, x1, y1))
    return placements


def _iter_strips(comp: Optional[str], roll: RollLayout, start_row: int, end_row: int, Wpx: int,
                cache: _ImageCache,
                progress: Optional[Callable[[int], None]],
                cancel: Optional[Callable[[], bool]]):
    placements = _band_placements(roll, Wpx)
    for band_start in range(start_row, end_row, BAND_ROWS):
        if cancel and cancel():
            raise ExportCancelled()
        band_end = min(end_row, band_start + BAND_ROWS)
        band = _render_band(placements, band_start, band_end, Wpx, cache)

        # Keep the original resampling boundaries. Only split after rendering.
        for y in range(0, len(band), ROWS_PER_STRIP):
            strip = band[y:y + ROWS_PER_STRIP]
            if comp == "lzw":
                yield imagecodecs.lzw_encode(imagecodecs.delta_encode(strip, axis=1))
            elif comp == "zlib":
                yield imagecodecs.zlib_encode(strip)
            else:
                yield strip.tobytes()

        if progress:
            progress(band_end - band_start)


def _estimate_bytes_per_row(roll: RollLayout, used_rows: int, width_px: int,
                            cache: _ImageCache, comp: str,
                            start_row: int = 0,
                            end_row: Optional[int] = None) -> float:
    """抽样压缩若干横带，估算压缩后每行字节数（取最差样本并留安全余量）。"""
    placements = _band_placements(roll, width_px)
    lo = max(0, start_row)
    hi = used_rows if end_row is None else min(used_rows, end_row)
    span = max(1, hi - lo)
    samples = 6
    worst = 0.0
    for k in range(samples):
        center = lo + int(span * (k + 0.5) / samples)
        b0 = max(lo, min(hi - BAND_ROWS, center - BAND_ROWS // 2))
        b1 = min(hi, b0 + BAND_ROWS)
        if b1 <= b0:
            continue
        band = _render_band(placements, b0, b1, width_px, cache)
        buf = io.BytesIO()
        tifffile.imwrite(buf, band, rowsperstrip=ROWS_PER_STRIP, compression=comp,
                         predictor=comp == "lzw",
                         photometric="rgb", metadata=None)
        worst = max(worst, buf.tell() / (b1 - b0))
    return max(worst, 1.0) * 1.2


def _write_tiff(path: Path, roll: RollLayout, s0: int, s1: int, width_px: int,
                cache: _ImageCache, comp: Optional[str], desc: str,
                on_rows: Callable[[int], None],
                cancel: Optional[Callable[[], bool]], start_number: int) -> tuple:
    """流式写入一个 TIFF 文件；失败时删除半成品。"""
    original = path
    number = start_number
    while True:
        path = original.with_name(f"{original.name}-{number}.tif")
        try:
            fh = open(path, "xb")
            break
        except FileExistsError:
            number += 1
    ok = False
    try:
        tif = tifffile.TiffWriter(fh, bigtiff=False)
        tif.write(
            _iter_strips(comp, roll, s0, s1, width_px, cache, on_rows, cancel),
            shape=(s1 - s0, width_px, 3),
            dtype=np.uint8,
            rowsperstrip=ROWS_PER_STRIP,
            predictor=comp == "lzw",
            metadata=None,
            extratags=[(274, "H", 1, 1, False)],
            compression=comp,
            photometric="rgb",
            resolution=(DPI, DPI),
            resolutionunit="INCH",
            software="AutoLayoutTool 1.0",
            description=desc,
            iccprofile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(),
        )
        tif.close()
        ok = True
    finally:
        fh.close()
        if not ok:
            try:
                os.remove(path)
            except OSError:
                pass
    return path, number


def _plan_range_segments(roll: RollLayout, s0: int, s1: int,
                         max_rows: int) -> List[Tuple[int, int, bool]]:
    """把已指定的 [s0, s1) 区间按单文件上限继续分段。

    区间两端由用户选定，本身不压图稿；中间因文件过大追加的切点也只能
    落在空档上。找不到合法切点时停止并提示缩短范围，绝不截断图稿。
    """
    segs: List[Tuple[int, int, bool]] = []
    start = s0
    while start < s1:
        if s1 - start <= max_rows:
            segs.append((start, s1, False))
            break
        limit = start + max_rows
        slack = int(min(GAP_SEARCH_SLACK_CM * PX_PER_CM, max_rows * 0.15))
        min_len = max(1, int(max_rows * 0.5))
        near_lo = max(start + min_len, limit - slack)
        cut = _find_gap_cut(roll, near_lo, limit)
        if cut is None:
            # 靠近上限没有空档时，允许向前找更早的合法切点，避免不必要的失败。
            cut = _find_gap_cut(roll, start, near_lo)
        if cut is not None and cut > start:
            segs.append((start, cut, False))
            start = cut
        else:
            raise ValueError(
                "节选范围超过单文件大小上限，且找不到不截断图稿的分段位置；"
                "请缩短节选范围后重试。")
    return segs


def _stack_bands(bands):
    """把若干横带按给定顺序首尾相接，返回 (合成卷, 总行数)。

    bands 为 [(卷, 起点 cm, 终点 cm), ...]，可来自不同卷/页（卷宽须一致）；
    图稿保持原横向位置，纵向坐标按各带依次上移；带内宽高仍按
    round(尺寸×PX) 直接换算，避免两段相减产生非等比误差。
    """
    first = bands[0][0]
    pieces: List[Placement] = []
    total_rows = 0
    for roll, start_cm, end_cm in bands:
        if abs(roll.width_cm - first.width_cm) > 0.01:
            raise ValueError("多卷/多页的卷宽不一致，无法合并导出。")
        band_rows = max(1, int(round((end_cm - start_cm) * PX_PER_CM)))
        picked = []
        for p in roll.placements:
            if p.bottom_cm <= start_cm + 1e-6 or p.y_cm >= end_cm - 1e-6:
                continue
            y_rel = max(0, int(round((p.y_cm - start_cm) * PX_PER_CM)))
            th = int(round(p.h_cm * PX_PER_CM))
            picked.append((p, y_rel, th))
            band_rows = max(band_rows, y_rel + th)
        for p, y_rel, th in picked:
            pieces.append(Placement(
                item=p.item, x_cm=p.x_cm,
                y_cm=(total_rows + y_rel) / PX_PER_CM,
                w_cm=p.w_cm, h_cm=th / PX_PER_CM, rotated=p.rotated))
        total_rows += band_rows
    stacked = RollLayout(first.index, first.width_cm, first.max_length_cm, pieces,
                         used_length_cm=total_rows / PX_PER_CM)
    return stacked, total_rows


def _resolve_bands(layout: LayoutResult, bands, selected_indices):
    """把 [(卷号, 起点 cm, 终点 cm), ...] 解析为 [(卷, 起点, 终点), ...]。

    selected_indices 指定时先剔除未选图稿再校验切缝——未选图稿不输出，
    即使跨越边界也不影响导出。
    """
    filtered: dict = {}
    resolved = []
    for roll_index, start_cm, end_cm in bands:
        start_cm = float(start_cm)
        end_cm = float(end_cm)
        if end_cm - start_cm <= 1e-6:
            continue
        if roll_index not in filtered:
            roll = next((r for r in layout.rolls if r.index == roll_index), None)
            if roll is None:
                raise ValueError("找不到第 %d 卷，无法节选导出。" % roll_index)
            kept = [p for p in roll.placements
                    if selected_indices is None or p.item.index in selected_indices]
            if not kept:
                raise ValueError("第 %d 卷没有可导出的图稿。" % roll_index)
            filtered[roll_index] = RollLayout(
                roll.index, roll.width_cm, roll.max_length_cm, kept,
                used_length_cm=roll.used_length_cm)
        roll = filtered[roll_index]
        # 用原始厘米坐标校验切缝：像素行换算会带来 <0.01mm 的往返误差，
        # 不能拿换算后的 y 去和 1e-6 cm 的容差比较。
        for cut_cm in (start_cm, end_cm):
            for p in roll.placements:
                if p.y_cm + 1e-4 < cut_cm < p.bottom_cm - 1e-4:
                    raise ValueError(
                        "节选边界 %.1f mm 处有图稿跨越，不能截断图稿，请重新选择导出范围。"
                        % (cut_cm * 10.0))
        resolved.append((roll, start_cm, end_cm))
    if not resolved:
        raise ValueError("节选长度过短，无法导出。")
    return resolved


def export_roll_bands(layout: LayoutResult, roll_index: int,
                      bands: List[Tuple[float, float]], out_base: Path,
                      compression: str = "lzw",
                      max_file_bytes: int = MAX_FILE_BYTES,
                      progress: Optional[Callable[[float, str], None]] = None,
                      cancel: Optional[Callable[[], bool]] = None,
                      selected_indices: Optional[Set[int]] = None) -> ExportResult:
    """把某一卷的若干横带按顺序拼成一张 TIFF 导出。

    bands 为 [(start_cm, end_cm), ...]，按输出顺序首尾相接，横带之间可以
    跳过未选区域（例如只想要第 1、4 个组合，中间两段不导出）。用于尾料
    节选的多组合拼版和自由框选多段图稿合并导出；文件过大需要分段时同样
    只允许在不压图稿的空档处切开，横向仍按整卷宽输出。
    """
    resolved = _resolve_bands(
        layout, [(roll_index, a, b) for a, b in bands], selected_indices)
    return _export_resolved(resolved, out_base, compression, max_file_bytes,
                            progress, cancel)


def export_layout_bands(layout: LayoutResult, bands, out_base: Path,
                        compression: str = "lzw",
                        max_file_bytes: int = MAX_FILE_BYTES,
                        progress: Optional[Callable[[float, str], None]] = None,
                        cancel: Optional[Callable[[], bool]] = None,
                        selected_indices: Optional[Set[int]] = None) -> ExportResult:
    """把多卷/多页的横带按顺序拼成一张 TIFF 导出。

    bands 为 [(roll_index, start_cm, end_cm), ...]；用于「导出剩余图稿」：
    未选图稿按卷/页顺序、纵向连续段合并成一张连续 TIFF。各卷卷宽须一致。
    """
    resolved = _resolve_bands(layout, bands, selected_indices)
    return _export_resolved(resolved, out_base, compression, max_file_bytes,
                            progress, cancel)


def _export_resolved(bands, out_base: Path, compression: str,
                     max_file_bytes: int,
                     progress: Optional[Callable[[float, str], None]],
                     cancel: Optional[Callable[[], bool]]) -> ExportResult:
    """把已解析的横带拼接后流式写入 TIFF（含单文件大小分段）。"""
    roll, used_rows = _stack_bands(bands)
    width_px = int(round(roll.width_cm * PX_PER_CM))
    s0 = 0
    s1 = used_rows
    if s1 - s0 < 1:
        raise ValueError("节选长度过短，无法导出。")

    row_bytes = width_px * 3
    max_rows = max(1, int((max_file_bytes - 2_000_000) // row_bytes))
    comp = None
    if compression in ("lzw", "LZW"):
        comp = "lzw"
    elif compression in ("deflate", "zip", "zlib", "ZIP"):
        comp = "zlib"

    out_base = Path(out_base)
    if out_base.suffix.lower() in (".tif", ".tiff"):
        out_base = out_base.with_suffix("")
    out_base.parent.mkdir(parents=True, exist_ok=True)

    slice_placements = list(roll.placements)
    missing: List[str] = []
    for p in slice_placements:
        if not p.item.content_sha256:
            continue
        try:
            actual = file_sha256(p.item.path)
        except OSError:
            if str(p.item.path) not in missing:
                missing.append(str(p.item.path))
            continue
        if actual != p.item.content_sha256:
            raise ValueError("图稿已变化，请重新选择并排版：%s" % p.item.path)
    if missing:
        raise ValueError(
            "以下 %d 张图稿的源文件无法读取，导出已停止：\n%s\n\n"
            "请恢复文件后重试。" % (len(missing), "\n".join(missing)))

    cache = _ImageCache(expected={str(p.item.path): p.item.content_sha256
                                  for p in slice_placements})
    fit_rows = max_rows
    if comp is not None and s1 - s0 > max_rows:
        bytes_per_row = _estimate_bytes_per_row(
            roll, used_rows, width_px, cache, comp, start_row=s0, end_row=s1)
        fit_rows = max(1, int(max_file_bytes * 0.95 / bytes_per_row))
    segs = _plan_range_segments(roll, s0, s1, fit_rows)

    files: List[ExportedFile] = []
    segments: List[SegmentInfo] = []
    warnings: List[str] = []
    total_rows = s1 - s0
    done_rows = 0

    def on_rows(rows):
        nonlocal done_rows
        done_rows += rows
        if progress:
            progress(min(done_rows / total_rows if total_rows else 1.0, 1.0),
                     "正在写入节选（%d 行 / 共 %d 行）" % (done_rows, total_rows))

    next_number = 1
    for si, (a0, a1, cut_through) in enumerate(segs, start=1):
        path, number = _write_tiff(
            out_base, roll, a0, a1, width_px, cache, comp,
            "AutoLayoutTool roll %d combination slice %d/%d 150dpi"
            % (roll.index, si, len(segs)),
            on_rows, cancel, next_number)
        next_number = number + 1
        files.append(ExportedFile(
            path=path, roll_index=roll.index, segment_index=si,
            segment_count=len(segs), width_px=width_px, height_px=a1 - a0,
            size_bytes=path.stat().st_size, cut_through_image=cut_through,
        ))
        segments.append(SegmentInfo(
            roll_index=roll.index, segment_index=si, segment_count=len(segs),
            start_row=a0, end_row=a1, cut_through_image=cut_through,
        ))
        if cut_through:
            warnings.append(
                "节选因单文件大小上限在 %.1f mm 处切开，该处图稿会被分成两段打印。"
                % (a1 / PX_PER_CM * 10.0))
        if progress:
            progress(min(done_rows / total_rows if total_rows else 1.0, 1.0),
                     "已完成节选第 %d 段" % si)
    return ExportResult(files=files, segments=segments, warnings=warnings)


def export_roll_slice(layout: LayoutResult, roll_index: int,
                      start_cm: float, end_cm: float, out_base: Path,
                      compression: str = "lzw",
                      max_file_bytes: int = MAX_FILE_BYTES,
                      progress: Optional[Callable[[float, str], None]] = None,
                      cancel: Optional[Callable[[], bool]] = None,
                      selected_indices: Optional[Set[int]] = None) -> ExportResult:
    """只导出某一卷 [start_cm, end_cm) 这一段（尾料节选打印）。

    selected_indices 指定时仅渲染这些图稿，未选图稿一律留白；图稿保持原
    横向位置与相对纵向位置。需要跨过未选区域拼接多段时用 export_roll_bands。
    """
    return export_roll_bands(layout, roll_index, [(start_cm, end_cm)], out_base,
                             compression=compression, max_file_bytes=max_file_bytes,
                             progress=progress, cancel=cancel,
                             selected_indices=selected_indices)


def export_layout(layout: LayoutResult, out_base: Path,
                  compression: str = "lzw",
                  max_file_bytes: int = MAX_FILE_BYTES,
                  progress: Optional[Callable[[float, str], None]] = None,
                  cancel: Optional[Callable[[], bool]] = None) -> ExportResult:
    """按页/卷导出 TIFF。out_base 可带或不带 .tif 后缀。"""
    out_base = Path(out_base)
    if out_base.suffix.lower() in (".tif", ".tiff"):
        out_base = out_base.with_suffix("")
    out_base.parent.mkdir(parents=True, exist_ok=True)

    width_px = int(round(layout.roll_width_cm * PX_PER_CM))
    row_bytes = width_px * 3
    max_rows = max(1, int((max_file_bytes - 2_000_000) // row_bytes))

    comp = None
    if compression in ("lzw", "LZW"):
        comp = "lzw"
    elif compression in ("deflate", "zip", "zlib", "ZIP"):
        comp = "zlib"

    plans = []          # (roll, used_rows)
    total_rows = 0
    for roll in layout.rolls:
        # 空页/空卷一律不导出：多页模式下页面长度列表可能按总长补齐出
        # 空尾页（如 4cm 总长、每页 3cm 得到 [3,1]），导出空页会多出
        # 一张全白白纸，也被图稿张数核对当成错误。
        if not roll.placements:
            continue
        used_rows = (max(int(round(roll.max_length_cm * PX_PER_CM)),
                         max((_placement_px(p, width_px)[3] for p in roll.placements), default=0))
                     if layout.page_mode else _roll_used_rows(roll))
        plans.append((roll, used_rows))
        total_rows += used_rows

    if not plans:
        raise ValueError("没有可导出的图稿。")

    missing: List[str] = []
    for roll, _ in plans:
        for p in roll.placements:
            if not p.item.content_sha256:
                continue
            try:
                actual = file_sha256(p.item.path)
            except OSError:
                if str(p.item.path) not in missing:
                    missing.append(str(p.item.path))
                continue
            if actual != p.item.content_sha256:
                raise ValueError("图稿已变化，请重新选择并排版：%s" % p.item.path)

    if missing:
        raise ValueError(
            "以下 %d 张图稿的源文件无法读取（可能已被移动、删除，或网络共享/外接盘断开），"
            "导出已停止：\n%s\n\n请恢复文件后重试，或重新扫描批次再排版导出。"
            % (len(missing), "\n".join(missing)))

    cache = _ImageCache(expected={str(p.item.path): p.item.content_sha256
                                  for roll, _ in plans for p in roll.placements})
    files: List[ExportedFile] = []
    segments: List[SegmentInfo] = []
    warnings: List[str] = []
    done_rows = 0

    next_number = 1
    for roll, used_rows in plans:
        unit = "第 %d 页" % roll.index if layout.page_mode else "第 %d 卷" % roll.index

        def on_rows(rows, _unit=unit):
            nonlocal done_rows
            done_rows += rows
            if progress:
                frac = done_rows / total_rows if total_rows else 1.0
                progress(min(frac, 1.0),
                         "正在写入%s（%d 行 / 共 %d 行）"
                         % (_unit, done_rows, total_rows))

        # 按压缩后的实际大小估算可放入一个文件的行数；估不出来时按原始像素算
        fit_rows = max_rows
        if comp is not None and used_rows > max_rows:
            bytes_per_row = _estimate_bytes_per_row(
                roll, used_rows, width_px, cache, comp)
            fit_rows = max(1, int(max_file_bytes * 0.95 / bytes_per_row))
        if fit_rows >= used_rows:
            segs = [(0, used_rows, False)]
        else:
            segs = _plan_segments(roll, used_rows, fit_rows,
                                  avoid_cut=layout.page_mode)

        for si, (s0, s1, cut_through) in enumerate(segs, start=1):
            path, number = _write_tiff(out_base, roll, s0, s1, width_px, cache, comp,
                        "AutoLayoutTool roll %d segment %d/%d 150dpi"
                        % (roll.index, si, len(segs)),
                        on_rows, cancel, next_number)
            next_number = number + 1

            size_bytes = path.stat().st_size
            files.append(ExportedFile(
                path=path, roll_index=roll.index, segment_index=si,
                segment_count=len(segs), width_px=width_px, height_px=s1 - s0,
                size_bytes=size_bytes, cut_through_image=cut_through,
            ))
            segments.append(SegmentInfo(
                roll_index=roll.index, segment_index=si, segment_count=len(segs),
                start_row=s0, end_row=s1, cut_through_image=cut_through,
            ))
            if cut_through:
                warnings.append(
                    "%s第 %d 段因单文件大小上限在图中切开（第 %.1f cm 处），"
                    "该处图稿会被分成两段打印，请留意拼接"
                    % (unit, si, s1 / PX_PER_CM))
            if size_bytes >= max_file_bytes:
                warnings.append("%s第 %d 段文件接近上限：%.2f GB"
                                % (unit, si, size_bytes / 1e9))

            if progress:
                progress(min(done_rows / total_rows if total_rows else 1.0, 1.0),
                         "已完成%s第 %d 段" % (unit, si))

    return ExportResult(files=files, segments=segments, warnings=warnings)
