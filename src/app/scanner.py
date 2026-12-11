# -*- coding: utf-8 -*-
"""批次文件夹扫描：读取像素尺寸、DPI、颜色模式并做命名校验。"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import List, Optional

from PIL import Image, ImageOps

from .models import DPI, ImageItem, ScanResult
from .naming import natural_key, parse_expected_count, parse_size_from_name, validate_item

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png"}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _swap_for_orientation(size, orientation) -> tuple:
    if orientation in (5, 6, 7, 8):
        return size[1], size[0]
    return size


def _read_dpi(im: Image.Image):
    dpi = im.info.get("dpi")
    dx = dy = None
    if isinstance(dpi, (tuple, list)) and len(dpi) >= 2:
        try:
            dx, dy = float(dpi[0]), float(dpi[1])
        except (TypeError, ValueError):
            dx = dy = None
    elif isinstance(dpi, (int, float)):
        dx = dy = float(dpi)
    if not dx or dx < 10 or not dy or dy < 10:
        return DPI, DPI, False
    return dx, dy, True


def _load_item(path: Path, index: int, warnings: List[str]) -> Optional[ImageItem]:
    """读取单个图稿文件并生成 ImageItem；读取失败返回 None。"""
    try:
        content_sha256 = file_sha256(path)
        with Image.open(path) as im:
            orientation = im.getexif().get(274)
            w, h = _swap_for_orientation(im.size, orientation)
            dx, dy, dpi_ok = _read_dpi(im)
            dx, dy = _swap_for_orientation((dx, dy), orientation)
            mode = im.mode
        if file_sha256(path) != content_sha256:
            raise ValueError("Image changed during scan")
    except Exception as exc:  # noqa: BLE001
        warnings.append("无法读取图片，已跳过：%s（%s）" % (path.name, exc))
        return None

    actual_w = w / dx * 2.54
    actual_h = h / dy * 2.54

    named_w, named_h, is_circle = parse_size_from_name(path.stem)
    item = ImageItem(
        index=index,
        path=path,
        filename=path.name,
        width_px=w,
        height_px=h,
        dpi_x=dx,
        dpi_y=dy,
        mode=mode,
        content_sha256=content_sha256,
        actual_w_cm=round(actual_w, 2),
        actual_h_cm=round(actual_h, 2),
        named_w_cm=named_w,
        named_h_cm=named_h,
        is_circle=is_circle,
    )

    if not dpi_ok:
        item.warnings.append(
            "文件未写入 DPI，已按 150dpi 换算（像素 %d×%d）" % (w, h)
        )
    elif abs(dx - DPI) > 0.5 or abs(dy - DPI) > 0.5:
        item.warnings.append(
            "文件 DPI 为 %.0f×%.0f，不是 150；实际尺寸按文件 DPI 换算，请确认原图"
            % (dx, dy)
        )
    if mode not in ("RGB", "L"):
        item.warnings.append("图片颜色模式为 %s，导出时将转换为 RGB" % mode)
    if is_circle and abs(actual_w - actual_h) > 1.0:
        item.warnings.append(
            "命名标注为圆形，但实际像素不是正方形（%.2f×%.2fcm）" % (actual_w, actual_h)
        )

    validate_item(item)
    return item


def scan_folder(folder: Path) -> ScanResult:
    folder = Path(folder)
    warnings: List[str] = []
    files = []
    if not folder.is_dir():
        raise FileNotFoundError("批次文件夹不存在：%s" % folder)

    for p in folder.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith(".") or p.name.startswith("~$"):
            continue
        if p.suffix.lower() in SUPPORTED_EXTS:
            files.append(p)

    files.sort(key=lambda p: natural_key(p.name))

    items: List[ImageItem] = []
    for path in files:
        item = _load_item(path, len(items) + 1, warnings)
        if item is not None:
            items.append(item)

    if not items:
        warnings.append("文件夹内没有找到可用的 JPG/PNG 图稿。")

    folder_name = folder.name
    expected = parse_expected_count(folder_name)
    if expected is None:
        folder_note = "文件夹名未标注张数（如「19张」），跳过张数核对"
    else:
        folder_note = "文件夹名标注 %d 张，实际找到 %d 个图稿文件" % (expected, len(items))
        if expected != len(items):
            warnings.append(
                "张数不一致：文件夹名标注 %d 张，实际找到 %d 个图稿（可能含已排除文件）"
                % (expected, len(items))
            )

    return ScanResult(
        folder=folder,
        items=items,
        expected_count=expected,
        folder_note=folder_note,
        warnings=warnings,
    )


def scan_files(paths: List[Path], label: str = "剩余清单",
               source: str = "来自剩余清单") -> ScanResult:
    """按文件路径建立批次：剩余清单、手动挑选图稿、补图都走这里。

    source 只影响界面/报表里的来源说明文字。
    """
    warnings: List[str] = []
    items: List[ImageItem] = []
    missing = 0
    for p in paths:
        path = Path(p)
        if not path.is_file():
            warnings.append("图稿文件不存在或已移动，已跳过：%s" % path)
            missing += 1
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            warnings.append("图稿文件格式不支持，已跳过：%s" % path.name)
            continue
        item = _load_item(path, len(items) + 1, warnings)
        if item is not None:
            items.append(item)
    if not items:
        warnings.append("没有可用的图稿文件。")

    folder = Path(paths[0]).parent if paths else Path(label)
    return ScanResult(
        folder=folder,
        items=items,
        expected_count=None,
        folder_note="%s：%d 张（跳过 %d 个）" % (source, len(items), missing),
        warnings=warnings,
    )


def apply_exclusion(scan: ScanResult, exclude_mismatched: bool) -> None:
    """按用户确认结果设置排除标记。"""
    for item in scan.items:
        if item.mismatch and exclude_mismatched:
            item.excluded = True
            item.exclude_reason = "尺寸校验不符，用户确认暂不排入"
        else:
            item.excluded = False
            item.exclude_reason = ""
