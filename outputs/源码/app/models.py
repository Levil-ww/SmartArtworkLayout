# -*- coding: utf-8 -*-
"""核心数据模型与单位换算。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

DPI = 150.0
PX_PER_CM = DPI / 2.54          # 59.0551...
UNITS_PER_CM = 100              # 内部排布精度：0.1mm
GAP_DEFAULT_MM = 3.0


def cm_to_units(cm: float) -> int:
    return int(round(cm * UNITS_PER_CM))


def units_to_cm(units: int) -> float:
    return units / UNITS_PER_CM


@dataclass
class ImageItem:
    """一张图稿（尺寸均为视觉方向、含出血的实际尺寸）。"""

    index: int
    path: Path
    filename: str
    width_px: int
    height_px: int
    dpi_x: float
    dpi_y: float
    mode: str
    actual_w_cm: float
    actual_h_cm: float
    named_w_cm: Optional[float] = None       # 文件名中的规格（原始顺序）
    named_h_cm: Optional[float] = None
    is_circle: bool = False
    warnings: List[str] = field(default_factory=list)
    mismatch: bool = False
    mismatch_detail: str = ""
    excluded: bool = False
    exclude_reason: str = ""

    @property
    def area_cm2(self) -> float:
        return self.actual_w_cm * self.actual_h_cm

    @property
    def short_cm(self) -> float:
        return min(self.actual_w_cm, self.actual_h_cm)

    @property
    def long_cm(self) -> float:
        return max(self.actual_w_cm, self.actual_h_cm)

    @property
    def named_text(self) -> str:
        if self.named_w_cm is None or self.named_h_cm is None:
            return "未识别"
        if self.is_circle:
            return "直径%g" % self.named_w_cm
        return "%g×%g" % (self.named_w_cm, self.named_h_cm)

    @property
    def actual_text(self) -> str:
        return "%.1f×%.1f mm" % (self.actual_w_cm * 10, self.actual_h_cm * 10)


@dataclass
class ScanResult:
    folder: Path
    items: List[ImageItem]
    expected_count: Optional[int]
    folder_note: str
    warnings: List[str] = field(default_factory=list)

    @property
    def mismatch_items(self) -> List[ImageItem]:
        return [i for i in self.items if i.mismatch]


@dataclass
class Placement:
    item: ImageItem
    x_cm: float
    y_cm: float
    w_cm: float          # 放置后的宽（含旋转）
    h_cm: float          # 放置后的高
    rotated: bool

    @property
    def right_cm(self) -> float:
        return self.x_cm + self.w_cm

    @property
    def bottom_cm(self) -> float:
        return self.y_cm + self.h_cm

    @property
    def area_cm2(self) -> float:
        return self.w_cm * self.h_cm

    @property
    def size_text(self) -> str:
        return "%.1f×%.1f" % (self.w_cm, self.h_cm)


@dataclass
class RollLayout:
    index: int
    width_cm: float
    max_length_cm: float
    placements: List[Placement] = field(default_factory=list)
    free_rects_cm: List[Tuple[float, float, float, float]] = field(default_factory=list)
    used_length_cm: float = 0.0

    @property
    def packed_area_cm2(self) -> float:
        return sum(p.area_cm2 for p in self.placements)

    @property
    def min_length_cm(self) -> float:
        """面积下界：本卷图稿铺满卷宽所需的最短长度（100% 理想值）。"""
        return (self.packed_area_cm2 / self.width_cm) if self.width_cm > 0 else 0.0

    @property
    def utilization_used(self) -> float:
        """已用布面利用率：排入面积 / (卷宽 × 实际用布长度)。"""
        area = self.width_cm * self.used_length_cm
        return (self.packed_area_cm2 / area) if area > 0 else 0.0

    @property
    def utilization_full(self) -> float:
        """整卷利用率：排入面积 / (卷宽 × 卷长)。"""
        area = self.width_cm * self.max_length_cm
        return (self.packed_area_cm2 / area) if area > 0 else 0.0

    @property
    def remaining_length_cm(self) -> float:
        return max(0.0, self.max_length_cm - self.used_length_cm)

    @property
    def interior_free_rects_cm(self) -> List[Tuple[float, float, float, float]]:
        """卷内空档：完全落在实际用布长度内的空档，不含卷尾剩余。"""
        limit = self.used_length_cm + 0.01
        return [fr for fr in self.free_rects_cm if fr[1] + fr[3] <= limit]

    @property
    def interior_free_area_cm2(self) -> float:
        return sum(fw * fh for _, _, fw, fh in self.interior_free_rects_cm)

    @property
    def interior_free_ratio(self) -> float:
        """卷内空档面积 / (卷宽 × 实际用布长度)。"""
        area = self.width_cm * self.used_length_cm
        return (self.interior_free_area_cm2 / area) if area > 0 else 0.0

    @property
    def min_placed_side_cm(self) -> float:
        return min((min(p.w_cm, p.h_cm) for p in self.placements), default=0.0)

    def placements_sorted(self) -> List[Placement]:
        return sorted(self.placements, key=lambda p: (p.y_cm, p.x_cm, p.item.index))


@dataclass
class Suggestion:
    roll_index: int
    w_cm: float
    h_cm: float
    area_cm2: float
    count: int = 1
    note: str = ""

    @property
    def text(self) -> str:
        s = "%.1f×%.1f cm" % (self.w_cm, self.h_cm)
        if self.count > 1:
            s += " × %d 张" % self.count
        s += "（共约 %.2f㎡）" % (self.area_cm2 / 10000.0)
        if self.note:
            s += "，" + self.note
        return s


@dataclass
class LayoutResult:
    folder: Path
    items: List[ImageItem]
    rolls: List[RollLayout]
    unplaced: List[ImageItem]
    excluded: List[ImageItem]
    suggestions: List[Suggestion]
    expected_count: Optional[int]
    warnings: List[str] = field(default_factory=list)
    roll_width_cm: float = 144.0
    roll_length_cm: float = 3000.0
    gap_cm: float = 0.3
    elapsed_sec: float = 0.0
    area_bound_length_cm: float = 0.0
    geom_bound_length_cm: float = 0.0
    search_trials: int = 0
    single_roll: bool = False      # 单卷模式：只排当前这一卷，其余进入未排清单
    filler_indices: List[int] = field(default_factory=list)
    original_utilization: Optional[float] = None

    @property
    def filler_count(self) -> int:
        return len(self.filler_indices)

    @property
    def filler_packed_count(self) -> int:
        return sum(p.item.index in self.filler_indices for r in self.rolls for p in r.placements)

    @property
    def packed_count(self) -> int:
        return sum(len(r.placements) for r in self.rolls)

    @property
    def packed_area_cm2(self) -> float:
        return sum(r.packed_area_cm2 for r in self.rolls)

    @property
    def total_roll_area_cm2(self) -> float:
        return sum(r.width_cm * r.used_length_cm for r in self.rolls)

    @property
    def utilization_upper_bound(self) -> Optional[float]:
        """单卷已排图稿的宽松理论上界；不代表可实际达到。"""
        if len(self.rolls) != 1 or self.geom_bound_length_cm <= 0:
            return None
        return min(1.0, self.area_bound_length_cm / self.geom_bound_length_cm)

    @property
    def overall_utilization(self) -> float:
        """按实际用布长度计算的综合利用率。"""
        used = sum(r.width_cm * r.used_length_cm for r in self.rolls)
        return (self.packed_area_cm2 / used) if used > 0 else 0.0

    @property
    def total_used_length_cm(self) -> float:
        return sum(r.used_length_cm for r in self.rolls)

    @property
    def tail_length_cm(self) -> float:
        """各卷卷尾剩余长度合计（未计入利用率）。"""
        return sum(r.remaining_length_cm for r in self.rolls)

    @property
    def interior_free_area_cm2(self) -> float:
        return sum(r.interior_free_area_cm2 for r in self.rolls)

    @property
    def low_utilization_rolls(self) -> List[RollLayout]:
        """存在明显卷内空档的卷；单纯卷尾剩余不算。"""
        return [r for r in self.rolls if r.interior_free_ratio >= 0.05]

    @property
    def count_mismatch(self) -> bool:
        return self.expected_count is not None and self.expected_count != self.packed_count - self.filler_packed_count


@dataclass
class SegmentInfo:
    roll_index: int
    segment_index: int
    segment_count: int
    start_row: int
    end_row: int
    cut_through_image: bool

    @property
    def height_px(self) -> int:
        return self.end_row - self.start_row


@dataclass
class ExportedFile:
    path: Path
    roll_index: int
    segment_index: int
    segment_count: int
    width_px: int
    height_px: int
    size_bytes: int
    cut_through_image: bool


@dataclass
class ExportResult:
    files: List[ExportedFile]
    segments: List[SegmentInfo]
    warnings: List[str] = field(default_factory=list)
    report_path: Optional[Path] = None

