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
UTIL_TARGET = 0.95              # 目标利用率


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
    content_sha256: str = ""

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
class Combination:
    """一整幅可横切的排版组合：上下边界都是不压住任何图稿的整幅横切线。

    多个组合首尾相接组成整版；任一组合（或连续几个组合）都能单独裁下来
    打印，用于消耗卷尾余料。
    """

    index: int                 # 从 1 开始
    start_cm: float
    end_cm: float
    count: int                 # 组合内图稿张数

    @property
    def length_cm(self) -> float:
        return round(self.end_cm - self.start_cm, 2)

    @property
    def length_mm(self) -> float:
        return round(self.length_cm * 10.0, 1)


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
        """卷内空档：落在实际用布长度内的空档，不含卷尾剩余。

        对跨越 used_length 边界的空闲矩形做截断，只保留用布内的部分；
        y_start 本身就在用布之外的矩形（纯卷尾）直接丢弃。
        """
        limit = self.used_length_cm
        out: List[Tuple[float, float, float, float]] = []
        for fx, fy, fw, fh in self.free_rects_cm:
            if fy >= limit:
                continue
            fe = fy + fh
            if fe <= limit + 0.01:
                out.append((fx, fy, fw, fh))
            else:
                # 跨越边界：截断到 used_length
                out.append((fx, fy, fw, round(limit - fy, 2)))
        return out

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

    def seam_positions_cm(self) -> List[float]:
        """返回可整幅横切的位置（cm），含卷头 0 与用布末尾。

        某个 y 只有完全不压住任何图稿（没有任何图稿跨越它）时才是合法切缝；
        这样切下来的一段可以直接拿去单独打印，不会把图稿剪断。
        """
        if not self.placements:
            return [0.0]
        cand = {0.0, round(self.used_length_cm, 2)}
        for p in self.placements:
            cand.add(round(p.y_cm, 2))
            cand.add(round(p.bottom_cm, 2))
        seams: List[float] = []
        for y in sorted(cand):
            if y < -1e-6 or y > self.used_length_cm + 1e-6:
                continue
            if any(p.y_cm + 1e-6 < y < p.bottom_cm - 1e-6 for p in self.placements):
                continue
            if not seams or y - seams[-1] > 1e-6:
                seams.append(y)
        return seams

    def combinations(self, min_length_cm: float = 5.0) -> List[Combination]:
        """按整幅切缝把本卷拆成首尾相接的组合列表。

        min_length_cm 只用于合并切缝间过短的碎片（例如两个紧邻切缝之间的
        一条 3mm 间距带），不会移动任何切缝位置，因此合并后的组合仍然可切。
        """
        seams = self.seam_positions_cm()
        if len(seams) < 2:
            return []
        raw = [(a, b) for a, b in zip(seams, seams[1:]) if b - a > 1e-6]
        merged: List[List[float]] = []
        for a, b in raw:
            if merged and (b - a < min_length_cm or merged[-1][1] - merged[-1][0] < min_length_cm):
                merged[-1][1] = b
            else:
                merged.append([a, b])
        out: List[Combination] = []
        for i, (a, b) in enumerate(merged, start=1):
            count = sum(1 for p in self.placements
                        if a - 1e-6 <= (p.y_cm + p.bottom_cm) / 2.0 < b + 1e-6)
            out.append(Combination(index=i, start_cm=round(a, 2),
                                   end_cm=round(b, 2), count=count))
        return out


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
class FillerSpec:
    """一张补图的建议尺寸（填入卷内空档，不增加实际用布长度）。"""

    w_cm: float
    h_cm: float
    count: int = 1
    hole_w_cm: float = 0.0      # 对应空档的宽（含间距）
    hole_h_cm: float = 0.0

    @property
    def area_cm2(self) -> float:
        return self.w_cm * self.h_cm * self.count

    @property
    def text(self) -> str:
        s = "%.1f×%.1f cm" % (self.w_cm, self.h_cm)
        if self.count > 1:
            s += " × %d 张" % self.count
        s += "（%.2f ㎡）" % (self.area_cm2 / 10000.0)
        return s


@dataclass
class FillerPlan:
    """补图方案：默认补到卷内可达到的最优利用率（也可指定目标值）。"""

    target: float = UTIL_TARGET
    utilization: float = 0.0
    used_length_cm: float = 0.0
    target_length_cm: float = 0.0        # 仅靠重排达到目标时允许的最大用布长度
    needed_area_cm2: float = 0.0         # 补图方案合计面积（指定目标时为补足目标的差额）
    hole_area_cm2: float = 0.0           # 可补空档（宽高均≥5cm）合计面积
    narrow_hole_cm2: float = 0.0         # 过窄、放不下补图的空档面积
    specs: List[FillerSpec] = field(default_factory=list)
    planned_area_cm2: float = 0.0
    projected_utilization: float = 0.0   # 按建议尺寸补图后的利用率
    max_utilization: float = 0.0         # 把所有可补空档填满时的利用率
    reaches_target: bool = False
    batch_can_fill: bool = False         # 本批图稿自身能否回填空档
    min_artwork_side_cm: float = 0.0

    @property
    def shortfall_cm(self) -> float:
        """想要仅靠重排达到目标，用布还需缩短的长度。"""
        return max(0.0, self.used_length_cm - self.target_length_cm)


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
    page_mode: bool = False
    filler_indices: List[int] = field(default_factory=list)
    original_utilization: Optional[float] = None
    pattern_source: str = ""       # 本次采用的骨架模式/模板来源，空表示原算法

    @property
    def filler_count(self) -> int:
        return len(self.filler_indices)

    @property
    def filler_packed_count(self) -> int:
        return sum(p.item.index in self.filler_indices for r in self.rolls for p in r.placements)

    @property
    def unplaced_originals(self) -> List[ImageItem]:
        """未排入的原图稿（不含上传的补图）。"""
        return [i for i in self.unplaced if i.index not in self.filler_indices]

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
    def effective_width_cm(self) -> float:
        """本卷按高度平均的排布宽度（cm）。

        逐 1cm 高度切片取该高度上最右侧图块的边界，按高度平均，
        反映整卷实际用到的宽度水平；比「纯面积 100%」更贴近实际。
        """
        if not self.rolls or self.roll_width_cm <= 0:
            return 0.0
        W = self.roll_width_cm
        acc = 0.0
        total_h = 0.0
        for r in self.rolls:
            H = r.used_length_cm
            if H <= 0:
                continue
            placements = r.placements
            y = 0.0
            step = 1.0
            acc_r = 0.0
            while y < H:
                ym = y + step / 2.0
                right = max((p.x_cm + p.w_cm for p in placements
                             if p.y_cm <= ym < p.y_cm + p.h_cm), default=0.0)
                acc_r += min(W, right) * min(step, H - y)
                y += step
            acc += acc_r
            total_h += H
        return (acc / total_h) if total_h > 0 else 0.0

    @property
    def max_fillable_hole_cm(self) -> float:
        """卷内空档中「最宽可容纳图稿」的短边尺寸（cm）。

        取各空档矩形短边的最大值；小于本批最窄图时，说明这些空档
        任何一张图都放不进，不是排法没优化。
        """
        best = 0.0
        for r in self.rolls:
            for (_x, _y, w, h) in r.interior_free_rects_cm:
                best = max(best, min(w, h))
        return best

    @property
    def largest_hole_cm(self) -> tuple:
        """面积最大的卷内空档 (w, h)（cm）。"""
        best = (0.0, 0.0)
        best_area = 0.0
        for r in self.rolls:
            for (_x, _y, w, h) in r.interior_free_rects_cm:
                if w * h > best_area:
                    best_area = w * h
                    best = (w, h)
        return best

    @property
    def fillable_hole_area_cm2(self) -> float:
        """真正能放进本批图稿的空档面积（cm²）。

        同时检查空档的宽和高能否容纳某张图的某个朝向，
        只按最窄边判断会高估可回填面积。
        """
        sizes = set()
        for r in self.rolls:
            for p in r.placements:
                a, b = round(p.item.actual_w_cm, 1), round(p.item.actual_h_cm, 1)
                sizes.add((a, b))
                sizes.add((b, a))
        if not sizes:
            return 0.0
        total = 0.0
        for r in self.rolls:
            for (_x, _y, w, h) in r.interior_free_rects_cm:
                if any(sw <= w + 1e-6 and sh <= h + 1e-6 for sw, sh in sizes):
                    total += w * h
        return total

    @property
    def hole_area_cm2(self) -> float:
        return sum(w * h for r in self.rolls for (_x, _y, w, h) in r.interior_free_rects_cm)



    @property
    def min_artwork_side_cm(self) -> float:
        """本批已排图稿的最窄边（cm）。"""
        Sides = [min(p.w_cm, p.h_cm) for r in self.rolls for p in r.placements]
        return min(Sides) if Sides else 0.0

    @property
    def reachable_utilization(self) -> Optional[float]:
        """参考有效宽度占比 = 有效排布宽度 ÷ 卷宽（仅为参考，非可达值）。"""
        if not self.rolls or self.roll_width_cm <= 0:
            return None
        eff = self.effective_width_cm
        if eff <= 0:
            return None
        # 上限不应低于当前实际利用率（个别布局的右边条分布较碎时取实际值）
        return min(1.0, max(self.overall_utilization, eff / self.roll_width_cm))

    @property
    def overall_utilization(self) -> float:
        """按真实耗料长度计算的综合利用率。

        多页模式：中间页导出时按整页长落盘，排不满的部分也已消耗，所以分母
        用各页 max_length_cm（末页已在出卷时截为实际用布）。若仍按各页排入
        长度相加，会出现「新一次把中间页排得更满、相加数字反而变大」的错觉。
        多卷模式：各卷独立消耗，按各卷实际用布长度计。
        """
        if self.page_mode:
            used = sum(r.width_cm * r.max_length_cm for r in self.rolls)
        else:
            used = sum(r.width_cm * r.used_length_cm for r in self.rolls)
        return (self.packed_area_cm2 / used) if used > 0 else 0.0

    @property
    def material_length_cm(self) -> float:
        """真实耗料长度：多页模式中间页按整页长计、末页按实际用布；多卷为各卷之和。"""
        if self.page_mode:
            return sum(r.max_length_cm for r in self.rolls)
        return sum(r.used_length_cm for r in self.rolls)

    def roll_utilization(self, roll: "RollLayout") -> float:
        """用于展示的单页/单卷利用率。

        多页模式按该页真实耗料算（中间页=整页长，末页=实际用布），与实际用料
        一致；多卷模式按该卷实际用布长度算。
        """
        return roll.utilization_full if self.page_mode else roll.utilization_used

    @property
    def total_used_length_cm(self) -> float:
        return sum(r.used_length_cm for r in self.rolls)

    @property
    def tail_length_cm(self) -> float:
        """各卷卷尾剩余长度合计（未计入利用率）。"""
        return sum(r.remaining_length_cm for r in self.rolls)

    @property
    def tail_available_cm(self) -> float:
        """设定卷长内尚未使用的尾部长度（可用于补图）。

        多页模式下最后一页按实际用布截断，这里按设定卷长计算真正剩余的卷料。
        """
        if not self.rolls:
            return 0.0
        if self.page_mode:
            return max(0.0, self.roll_length_cm - self.rolls[-1].used_length_cm)
        return self.rolls[-1].remaining_length_cm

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

