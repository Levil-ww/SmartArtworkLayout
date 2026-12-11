# -*- coding: utf-8 -*-
"""文件名规格解析、批次张数解析与尺寸交叉校验。"""
from __future__ import annotations

import re
from typing import Optional, Tuple

from .models import ImageItem

BLEED_TOTAL_CM = 1.0          # 命名 + 1cm ≈ 实际（每边 0.5cm 出血）


def export_batch_name(folder_name: str) -> str:
    name = folder_name.strip()
    match = re.match(r"^(\d{8})(?=\D|$)", name)
    return match.group(1) if match else name
SIZE_TOLERANCE_CM = 1.0       # 超过 1cm 视为异常

_CIRCLE_RE = re.compile(r"直径\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_CIRCLE_SUFFIX_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:cm|厘米|公分)?\s*直径", re.IGNORECASE)
_RECT_RE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*[x×X*＊]\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
# 张数识别相关正则（均锚定字符串尾部，允许末尾有 ")" 闭合）
_COUNT_EXPR_TAIL_RE = re.compile(r"(\d+)\s*([+\-])\s*(\d+)\s*张?\s*\)?\s*$")
_COUNT_WITH_UNIT_RE = re.compile(r"(\d+)\s*张\s*\)?\s*$")
_COUNT_BARE_TAIL_RE = re.compile(r"(?<=[-\)\s])(\d+)\s*\)?\s*$")


def _plausible(v: float) -> bool:
    return 1.0 <= v <= 2000.0


def parse_size_from_name(name: str) -> Tuple[Optional[float], Optional[float], bool]:
    """从文件名中解析尺寸，返回 (宽, 高, 是否圆形)。

    以最后一个合法的尺寸标记为准（文件名尾部通常才是真正的规格）。
    若同时出现直径与矩形，优先取出现位置更靠后的那个。
    """
    candidates = []  # (position, w, h, is_circle)

    for m in _RECT_RE.finditer(name):
        w, h = float(m.group(1)), float(m.group(2))
        if _plausible(w) and _plausible(h):
            candidates.append((m.start(), w, h, False))

    for m in _CIRCLE_RE.finditer(name):
        d = float(m.group(1))
        if _plausible(d):
            candidates.append((m.start(), d, d, True))

    for m in _CIRCLE_SUFFIX_RE.finditer(name):
        d = float(m.group(1))
        if _plausible(d):
            candidates.append((m.start(), d, d, True))

    if not candidates:
        return None, None, False

    candidates.sort(key=lambda c: c[0])
    _, w, h, is_circle = candidates[-1]
    return w, h, is_circle


def parse_expected_count(folder_name: str) -> Optional[int]:
    """从批次文件夹名解析末尾张数。

    支持以下格式（均匹配字符串尾部）：
    - 纯数字 + "张"：「19张」「32张)」
    - 纯数字（无单位）：「...多件)24」「...-多件24」
    - 带运算表达式：「39+1张」→ 40，「39-1」→ 38

    不匹配纯编号（如「26110739」）或尺寸数字（如「50x60」中的 60）。
    """
    name = folder_name.strip()

    # 1. 尾部算术表达式（39+1、39-1），允许带/不带"张"
    #    注意：表达式结果 ≤ 0 时继续尝试（避免 60-123 这种尺寸被误当表达式）
    m = _COUNT_EXPR_TAIL_RE.search(name)
    if m:
        a, op, b = int(m.group(1)), m.group(2), int(m.group(3))
        n = a + b if op == "+" else a - b
        if n > 0:
            return n
        # 结果不合法，继续尝试其他模式

    # 2. 带"张"单位的纯数字
    m = _COUNT_WITH_UNIT_RE.search(name)
    if m:
        n = int(m.group(1))
        if n > 0:
            return n

    # 3. 尾部无单位的纯数字（前面不能是乘号或数字，避免误识别尺寸/编号）
    m = _COUNT_BARE_TAIL_RE.search(name)
    if m:
        n = int(m.group(1))
        if n > 0:
            return n

    return None


def natural_key(text: str):
    """自然排序：让 2 排在 10 前面。"""
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", text)]


def validate_item(item: ImageItem) -> None:
    """按短边对短边、长边对长边，校验命名+1cm 与实际尺寸。"""
    item.warnings = [w for w in item.warnings if not w.startswith("尺寸校验")]
    if item.named_w_cm is None or item.named_h_cm is None:
        item.mismatch = False
        item.mismatch_detail = ""
        item.warnings.append("尺寸校验：未能从文件名识别规格，仅按实际像素尺寸排版")
        return

    expected = sorted([item.named_w_cm + BLEED_TOTAL_CM,
                       item.named_h_cm + BLEED_TOTAL_CM])
    actual = sorted([item.actual_w_cm, item.actual_h_cm])
    diff_short = actual[0] - expected[0]
    diff_long = actual[1] - expected[1]

    if abs(diff_short) > SIZE_TOLERANCE_CM + 1e-6 or abs(diff_long) > SIZE_TOLERANCE_CM + 1e-6:
        item.mismatch = True
        item.mismatch_detail = (
            "命名 %s（+10mm 应为 %.1f×%.1f）与实际 %.1f×%.1f 不符：短边差 %+.1fmm，长边差 %+.1fmm"
            % (item.named_text, expected[0] * 10, expected[1] * 10,
               item.actual_w_cm * 10, item.actual_h_cm * 10,
               diff_short * 10, diff_long * 10)
        )
        item.warnings.append("尺寸校验：" + item.mismatch_detail)
    else:
        item.mismatch = False
        item.mismatch_detail = ""
        item.warnings.append(
            "尺寸校验：命名 %s +10mm 与实际 %.1f×%.1f 吻合（差 %+.1f/%+.1fmm）"
            % (item.named_text, item.actual_w_cm * 10, item.actual_h_cm * 10,
               diff_short * 10, diff_long * 10)
        )
