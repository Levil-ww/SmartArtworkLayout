# -*- coding: utf-8 -*-
"""排版/导出报表（界面 HTML 与导出文本）。"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from .models import UTIL_TARGET, ExportResult, LayoutResult, ScanResult
from .packer import plan_fillers


def _fmt_util(v: float) -> str:
    return "%.1f%%" % (v * 100.0)


@dataclass
class LayoutCapEstimate:
    """报表用的空档构成与回填上限估算。"""

    gap_ratio: float = 0.0            # 3mm 间距占已用布面
    right_ratio: float = 0.0          # 右侧空带占已用布面
    internal_ratio: float = 0.0       # 内部/整段空白占已用布面
    avg_right_width_cm: float = 0.0   # 右侧空带按用布长度平均的宽度
    narrow_area_cm2: float = 0.0      # 短边不超过平均空带宽度的图稿面积
    narrow_count: int = 0
    cap_utilization: float = 0.0      # 仅右侧窄带可回填的估算值
    optimistic_utilization: float = 0.0  # 内部空档也全部回填的乐观上限


def _rect_union_area(rects: List[Tuple[float, float, float, float]]) -> float:
    """矩形并集面积（cm），用于统计实际占用的间隙带。"""
    if not rects:
        return 0.0
    xs = sorted({r[0] for r in rects} | {r[2] for r in rects})
    total = 0.0
    for x0, x1 in zip(xs, xs[1:]):
        if x1 <= x0 + 1e-9:
            continue
        spans = sorted((r[1], r[3]) for r in rects
                       if r[0] <= x0 + 1e-9 and r[2] >= x1 - 1e-9)
        covered = 0.0
        cur_a = cur_b = None
        for a, b in spans:
            if cur_a is None:
                cur_a, cur_b = a, b
            elif a <= cur_b + 1e-9:
                cur_b = max(cur_b, b)
            else:
                covered += cur_b - cur_a
                cur_a, cur_b = a, b
        if cur_a is not None:
            covered += cur_b - cur_a
        total += (x1 - x0) * covered
    return total


def _roll_void(roll) -> Tuple[float, float, float]:
    """返回 (右侧空带面积, 内部/整段空白面积, 实际用布面积)。"""
    W = roll.width_cm
    H = roll.used_length_cm
    ps = roll.placements
    if W <= 0 or H <= 0:
        return 0.0, 0.0, 0.0
    ys = {0.0, H}
    for p in ps:
        ys.add(max(0.0, p.y_cm))
        ys.add(min(H, p.y_cm + p.h_cm))
    ys = sorted(ys)
    right = internal = 0.0
    for y0, y1 in zip(ys, ys[1:]):
        dy = y1 - y0
        if dy <= 1e-9:
            continue
        active = [p for p in ps if p.y_cm <= y0 + 1e-9 and p.y_cm + p.h_cm >= y1 - 1e-9]
        if not active:
            internal += W * dy
            continue
        spans = sorted((max(0.0, p.x_cm), min(W, p.x_cm + p.w_cm)) for p in active)
        merged: List[List[float]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1] + 1e-9:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        prev = 0.0
        for a, b in merged:
            if a > prev + 1e-9:
                internal += (a - prev) * dy
            prev = max(prev, b)
        if prev < W - 1e-9:
            right += (W - prev) * dy
    return right, internal, W * H


def estimate_layout_cap(layout: LayoutResult) -> Optional[LayoutCapEstimate]:
    """估算现有图稿的回填上限与空档构成。

    口径：
    - 右侧空带：每个高度层最右图块到卷边之间的空白；
    - 3mm 间距：把每张图四周外扩半个间距后，并集面积比图稿面积多出的部分；
    - 右侧窄带值：只统计短边不超过“右侧空带平均宽度”的已排图稿，
      假设这些图最多能填掉同等面积的右侧空带；
    - 内部全填值：在右侧窄带值基础上，再把内部/整段空白全部视为可填。
      两个值都不含整体换层重排，不代表严格数学上界。
    """
    if not layout.rolls or layout.roll_width_cm <= 0 or layout.gap_cm < 0:
        return None
    half = layout.gap_cm / 2.0
    total_area = 0.0
    item_area = 0.0
    gap_area = 0.0
    right_area = 0.0
    internal_area = 0.0
    used_length = 0.0
    for roll in layout.rolls:
        W, H = roll.width_cm, roll.used_length_cm
        if W <= 0 or H <= 0:
            continue
        total_area += W * H
        used_length += H
        expanded = []
        roll_item_area = 0.0
        for p in roll.placements:
            area = p.w_cm * p.h_cm
            roll_item_area += area
            expanded.append((max(0.0, p.x_cm - half), max(0.0, p.y_cm - half),
                             min(W, p.x_cm + p.w_cm + half),
                             min(H, p.y_cm + p.h_cm + half)))
        item_area += roll_item_area
        gap_area += max(0.0, _rect_union_area(expanded) - roll_item_area)
        r, i, _ = _roll_void(roll)
        right_area += r
        internal_area += i
    if total_area <= 0:
        return None
    avg_right = right_area / used_length if used_length > 0 else 0.0
    narrow_area = 0.0
    narrow_count = 0
    for roll in layout.rolls:
        for p in roll.placements:
            if min(p.w_cm, p.h_cm) <= avg_right + 1e-9:
                narrow_area += p.w_cm * p.h_cm
                narrow_count += 1
    fillable = min(right_area, narrow_area)
    return LayoutCapEstimate(
        gap_ratio=gap_area / total_area,
        right_ratio=right_area / total_area,
        internal_ratio=internal_area / total_area,
        avg_right_width_cm=avg_right,
        narrow_area_cm2=narrow_area,
        narrow_count=narrow_count,
        cap_utilization=min(1.0, item_area / total_area + fillable / total_area),
        optimistic_utilization=min(
            1.0, item_area / total_area + fillable / total_area + internal_area / total_area),
    )


def unplaced_reason(it, layout: "LayoutResult") -> str:
    """未排入原因：单图本身超卷面，还是卷面已无匹配空档。"""
    if layout.page_mode:
        short_ = min(it.actual_w_cm, it.actual_h_cm)
        long_ = max(it.actual_w_cm, it.actual_h_cm)
        if short_ > layout.roll_width_cm:
            return ("单图 %.0f×%.0f mm 超出卷宽 %.0f mm（旋转也放不下），"
                    "任何页面都排不下，需换更宽卷或缩小图稿"
                    % (it.actual_w_cm * 10, it.actual_h_cm * 10,
                       layout.roll_width_cm * 10))
        if long_ > layout.roll_length_cm:
            return ("单图 %.0f×%.0f mm 超出页长 %.0f mm，任何页面都排不下"
                    % (it.actual_w_cm * 10, it.actual_h_cm * 10,
                       layout.roll_length_cm * 10))
        return "未能放入任何页面（尺寸或页面空档不足）"
    if it.index in layout.filler_indices:
        return "补图未能放入现有卷内空档"
    short_ = min(it.actual_w_cm, it.actual_h_cm)
    long_ = max(it.actual_w_cm, it.actual_h_cm)
    if short_ > layout.roll_width_cm or long_ > layout.roll_length_cm:
        return "单图超出卷面（超过卷宽或卷长）"
    if getattr(layout, "single_roll", False):
        return "本卷已排满，留待下一卷"
    return "卷面已无合适空档（长宽组合排不进）"


def _fmt_len(cm: float) -> str:
    return "%.1f mm" % (cm * 10.0)


def _uniq(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for s in items:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def has_content(layout: LayoutResult) -> bool:
    return bool(layout.rolls)


def build_report_text(layout: LayoutResult, scan: Optional[ScanResult] = None,
                      export_result: Optional[ExportResult] = None) -> str:
    lines: List[str] = []
    add = lines.append
    add("图稿自动智能排版 - 排版报表")
    add("生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    add("批次文件夹：%s" % layout.folder)
    add("")
    add("【参数】卷宽 %.0f mm，卷长 %.0f mm，图间距 %.1f mm，输出 150dpi"
        % (layout.roll_width_cm * 10, layout.roll_length_cm * 10, layout.gap_cm * 10))
    if getattr(layout, "single_roll", False):
        add("  模式：单页模式（只排当前这一页，其余图稿留待下一卷）")
    add("")
    add("【汇总】")
    add("  张数：%d 张，已排 %d，未排 %d" %
        (len(layout.items), layout.packed_count, len(layout.unplaced)))
    add("  已排除：  %d 张" % len(layout.excluded))
    add(("  页数：    %d 页" if layout.page_mode else "  卷数：    %d 卷") % len(layout.rolls))
    if layout.page_mode and len(layout.rolls) > 1:
        add("  利用率：")
        for r in layout.rolls:
            add("    第 %d 页：%s" % (r.index, _fmt_util(r.utilization_used)))
    else:
        add("  利用率：  %s" % _fmt_util(layout.overall_utilization))
    if layout.original_utilization is not None:
        add("  原图排版利用率：%s；补图 %d 张（已排 %d，未排 %d）" %
            (_fmt_util(layout.original_utilization), layout.filler_count, layout.filler_packed_count,
             layout.filler_count - layout.filler_packed_count))
    add("  实际用布合计：%s" % _fmt_len(layout.total_used_length_cm))
    if layout.geom_bound_length_cm > 0:
        add("  纯面积极限（忽略图宽与间距，实际不可达）：%s"
            % _fmt_len(layout.area_bound_length_cm))
        add("  当前用布比纯面积极限多：%s（差距主要来自图宽档位与图间间距）"
            % _fmt_len(max(0.0, layout.total_used_length_cm - layout.area_bound_length_cm)))
    if layout.rolls:
        ratio = (layout.interior_free_area_cm2 /
                 max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
        add("  卷内空档（不含卷尾）：%.2f㎡（%.1f%%）"
            % (layout.interior_free_area_cm2 / 10000.0, ratio * 100))
        add("  卷尾剩余（不计入利用率）：%s" % _fmt_len(layout.tail_available_cm))
        cap = estimate_layout_cap(layout)
        if cap is not None:
            add("  空档构成：右侧空带 %.1f%%，内部/整段空白 %.1f%%（3mm 间隙单独统计约 %.1f%%）"
                % (cap.right_ratio * 100, cap.internal_ratio * 100, cap.gap_ratio * 100))
            add("  右侧空带平均宽 %.1f cm；短边 ≤ %.1f cm 的已排图稿 %d 张（共 %.2f㎡）"
                % (cap.avg_right_width_cm, cap.avg_right_width_cm,
                   cap.narrow_count, cap.narrow_area_cm2 / 10000.0))
            add("  回填估算（当前排法，非全局上限）：仅右侧窄带 %s · 内部也全填 %s"
                % (_fmt_util(cap.cap_utilization), _fmt_util(cap.optimistic_utilization)))
            add("  说明：只估算现有已排图稿在当前排法下的局部回填能力；换层重排可能更高，"
                "不能据此判定全局上限。“补图建议”的可达值按新增理想补图计算，口径不同。")
            if layout.overall_utilization < 0.97 and cap.optimistic_utilization < 0.97:
                add("  按当前排法，局部回填估算为 %s；若要达到 97%%-98%%，需要改变高度分层、"
                    "跨页换图或复用已有人工列骨架，需另行搜索验证。"
                    % _fmt_util(cap.optimistic_utilization))
    add("  排版耗时：%.1f 秒" % layout.elapsed_sec)
    if getattr(layout, "pattern_source", ""):
        add("  方案来源：%s" % layout.pattern_source)
    if scan is not None:
        add("  文件夹标注：%s" % scan.folder_note)
        if scan.expected_count is not None:
            ok = scan.expected_count == layout.packed_count - layout.filler_packed_count
            add("  张数核对：标注 %d 张，已排 %d 张 -> %s"
                % (scan.expected_count, layout.packed_count - layout.filler_packed_count,
                   "一致" if ok else "不一致，请确认"))
    add("")

    if layout.overall_utilization < UTIL_TARGET:
        plan = plan_fillers(layout)
        if plan is not None and plan.specs:
            add("【补图建议】")
            add("  当前利用率 %s；补满卷内可补空档（%.2f㎡）可达 %s"
                % (_fmt_util(plan.utilization), plan.hole_area_cm2 / 10000.0,
                   _fmt_util(plan.projected_utilization)))
            if not plan.batch_can_fill:
                add("  本批图稿（最窄 %s）的长宽组合都放不进现有空档，需要另补窄幅图稿"
                    % _fmt_len(plan.min_artwork_side_cm))
            add("  建议补图（实际尺寸，可旋转；不是宽度上限）：")
            for s in plan.specs:
                add("    %s" % s.text)
            if not plan.reaches_target:
                add("  受空档形状/数量限制，空档补满约 %s"
                    % _fmt_util(plan.max_utilization))
            add("")
        elif plan is not None:
            add("【补图建议】")
            add("  当前利用率 %s；卷内没有 ≥5cm 的可补空档，补图无法提升利用率"
                % _fmt_util(plan.utilization))
            add("")

    add("【每页情况】" if layout.page_mode else "【每卷情况】")
    for i, r in enumerate(layout.rolls):
        if layout.page_mode:
            last = (i == len(layout.rolls) - 1)
            cap_cm = layout.roll_length_cm if last else r.max_length_cm
            remain_cm = max(0.0, cap_cm - r.used_length_cm)
            add("  第 %d 页：%d 张，用布 %s，卷尾剩余 %s，利用率 %s"
                % (r.index, len(r.placements), _fmt_len(r.used_length_cm),
                   _fmt_len(remain_cm),
                   _fmt_util(r.utilization_used)))
            continue
        add("  第 %d 卷：%d 张，用布 %s / %.0f mm，卷内空档 %.1f%%，卷尾剩余 %s，"
            "利用率 %s，占卷长上限比 %s，纯面积极限 %s"
            % (r.index, len(r.placements), _fmt_len(r.used_length_cm),
               r.max_length_cm * 10, r.interior_free_ratio * 100,
               _fmt_len(r.remaining_length_cm),
               _fmt_util(r.utilization_used),
               _fmt_util(r.utilization_full), _fmt_len(r.min_length_cm)))
    if layout.rolls and not layout.page_mode:
        add("  说明：利用率 = 排入面积 ÷（卷宽 × 实际用布）；卷尾未用部分不计入，"
            "可按需留作他用。「占卷长上限比」只反映实际用布占设定卷长的比例，"
            "卷长设得越大该值越低，不代表排得松。")
    if not layout.rolls:
        add("  （无）")
    add("")

    if layout.unplaced:
        if getattr(layout, "single_roll", False):
            add("【未排入清单】本卷已排满，以下 %d 张留待下一卷："
                % len(layout.unplaced))
        else:
            add("【未排入清单】")
        for it in layout.unplaced:
            reason = unplaced_reason(it, layout)
            add("  #%d  %s  实际 %.1f×%.1f mm  （%s）"
                % (it.index, ("[补图] " if it.index in layout.filler_indices else "") + it.filename, it.actual_w_cm * 10, it.actual_h_cm * 10, reason))
        add("")

    if layout.excluded:
        add("【尺寸校验未通过 / 已排除】")
        for it in layout.excluded:
            add("  #%d  %s  %s" % (it.index, it.filename, it.exclude_reason or it.mismatch_detail))
        add("")

    item_warnings = []
    for it in layout.items:
        for w in it.warnings:
            if w.startswith("尺寸校验：命名") and not it.mismatch:
                continue
            item_warnings.append("#%d %s：%s" % (it.index, it.filename, w))
    all_warnings = _uniq((scan.warnings if scan else []) + layout.warnings + item_warnings)
    if all_warnings:
        add("【告警】")
        for w in all_warnings:
            add("  - " + w)
        add("")

    if layout.suggestions:
        add("【卷内空档补图建议】仅统计图与图之间的空档，不含卷尾剩余；")
        add("以下空档尺寸可补图（旋转 90° 也可用）：")
        for s in layout.suggestions:
            add("  第 %d 卷：%s" % (s.roll_index, s.text))
        add("  说明：可上传补图填入当前卷内空档，最终以排版结果为准。")
        add("")

    tail_cm = layout.tail_available_cm
    if tail_cm >= 5.0 and layout.roll_width_cm > 0:
        add("【卷尾可用空间】卷尾还剩约 %s（宽 %s，约 %.2f㎡）。"
            % (_fmt_len(tail_cm), _fmt_len(layout.roll_width_cm),
               layout.roll_width_cm * tail_cm / 10000.0))
        add("  卷内空档放不下的补图可排到卷尾，但会延长实际用布，利用率按新的用布重算。")
        add("")

    if export_result is not None:
        add("【导出文件】")
        unit_name = "页" if layout.page_mode else "卷"
        for f in export_result.files:
            add("  %s" % f.path.name)
            add("      第 %d %s 第 %d/%d 段，%d×%d 像素，%.2f GB%s"
                % (f.roll_index, unit_name, f.segment_index, f.segment_count,
                   f.width_px, f.height_px, f.size_bytes / 1e9,
                   "，切割线经过图稿" if f.cut_through_image else ""))
        total = sum(f.size_bytes for f in export_result.files)
        add("  合计 %d 个文件，%.2f GB" % (len(export_result.files), total / 1e9))
        if export_result.warnings:
            add("  分段说明：")
            for w in export_result.warnings:
                add("    - " + w)
        add("")

    add("【排版明细】")
    add("  编号  卷  位置X,Y(mm)          尺寸(mm)      旋转  文件名")
    for r in layout.rolls:
        for p in r.placements_sorted():
            add("  #%-4d %-2d %8.2f,%-9.2f %7.1f×%-7.1f %-4s %s"
                % (p.item.index, r.index, p.x_cm * 10, p.y_cm * 10,
                   p.w_cm * 10, p.h_cm * 10,
                   "90°" if p.rotated else "0°",
                   ("[补图] " if p.item.index in layout.filler_indices else "") + p.item.filename))
    add("")
    return "\n".join(lines)


def _warning_summary(layout: LayoutResult, scan: Optional[ScanResult]) -> List[str]:
    """右侧只列需要关注的事项，文本报表保留逐项明细。"""
    messages = list(scan.warnings) if scan else []
    for w in layout.warnings:
        if w.startswith(("已并行比较", "收尾抛光（", "连续长卷采用", "联合精排采用")):
            continue
        if layout.excluded and w.startswith("已排除："):
            continue
        if layout.unplaced and w.startswith(("未排入：", "单图过大，无法排入：",
                                             "图稿超出页面尺寸，无法排入：", "未能排入任何页面：")):
            continue
        if re.match(r"第 \d+ 卷卷内空档 ", w):
            w = w.split("（", 1)[0].replace("卷卷内", "卷")
        elif w.startswith("后续搜索失败，已保留之前的最佳方案："):
            w = "后续搜索失败，已保留最佳方案"
        messages.append(w)

    groups = {}
    for it in layout.items:
        for w in _uniq(it.warnings):
            if w.startswith("文件 DPI 为") or (w.startswith("尺寸校验：命名") and not it.mismatch):
                continue
            if w.startswith("尺寸校验：命名"):
                w = "尺寸与文件名不符，请核对"
            elif w.startswith("尺寸校验：未能从文件名识别规格"):
                w = "未识别规格，按实际尺寸排版"
            elif w.startswith("文件未写入 DPI"):
                w = "缺少 DPI，按 150 dpi 换算"
            elif w.startswith("命名标注为圆形"):
                w = "标为圆形，实际宽高不等"
            groups.setdefault(w, []).append(it.index)
    for message, indices in groups.items():
        if len(indices) > 2:
            refs = "#%d 等 %d 张" % (indices[0], len(indices))
        else:
            refs = "、".join("#%d" % i for i in indices)
        messages.append("%s　%s" % (refs, message))
    return _uniq(messages)


def build_report_html(layout: LayoutResult, scan: Optional[ScanResult] = None,
                      export_result: Optional[ExportResult] = None) -> str:
    esc = html.escape
    css_table = "border-collapse:collapse;width:100%;"
    css_th = "padding:6px 8px;color:#4a5566;font-weight:bold;text-align:left;"
    css_td = "padding:6px 8px;"

    def cell(align: str = "left", striped: bool = False, header: bool = False) -> str:
        style = css_th if header else css_td
        if align != "left":
            style += "text-align:%s;" % align
        bg = "#f2f4f7" if header else ("#f7f9fc" if striped else "#ffffff")
        return "style='%s' bgcolor='%s'" % (style, bg)

    h: List[str] = []
    h.append("<html><body style='font-family:Microsoft YaHei UI, Microsoft YaHei; font-size:9.5pt; color:#2b3443;'>")
    h.append("<div style='color:#7a8595;font-size:8.5pt;margin:0 0 2px 0;'>%s　批次：%s</div>"
             % (datetime.now().strftime("%Y-%m-%d %H:%M"), esc(layout.folder.name)))
    h.append("<div style='color:#7a8595;font-size:8.5pt;margin:0 0 12px 0;'>卷宽 %.0f mm　卷长 %.0f mm　间距 %.1f mm　输出 150dpi%s</div>"
             % (layout.roll_width_cm * 10, layout.roll_length_cm * 10, layout.gap_cm * 10,
                "　<b style='color:#2563eb'>单页模式（只排当前这一页）</b>"
                if getattr(layout, "single_roll", False) else ""))

    count_text = "文件夹未标注张数"
    if scan is not None and scan.expected_count is not None:
        count_text = "标注 %d / 已排 %d %s" % (
            scan.expected_count, layout.packed_count - layout.filler_packed_count,
            "✔" if scan.expected_count == layout.packed_count - layout.filler_packed_count else "✘ 不一致")
    unplaced_n = len(layout.unplaced)
    if unplaced_n > 0:
        unplaced_html = "<b style='color:#c0392b;'>未排 %d</b>" % unplaced_n
    else:
        unplaced_html = "未排 0 ✔"
    summary_rows = [
        ("张数", "%d 张 · 已排 %d · %s"
         % (len(layout.items), layout.packed_count, unplaced_html)),
        ("卷数", "<b>%d 卷</b>" % len(layout.rolls)),
        ("实际用布", "%s" % _fmt_len(layout.total_used_length_cm)),
    ]
    if layout.page_mode:
        summary_rows[1] = ("页数", "%d 页" % len(layout.rolls))
    # 利用率：单值 or 多页每行一个；如有补图，补图信息附在利用率值后面
    util_value_parts = []
    if layout.page_mode and len(layout.rolls) > 1:
        util_value_parts.extend(
            "第 %d 页 <b>%s</b>" % (r.index, _fmt_util(r.utilization_used))
            for r in layout.rolls)
    else:
        util_value_parts.append("<b>%s</b>" % _fmt_util(layout.overall_utilization))
    if layout.original_utilization is not None:
        util_value_parts.append(
            "原图 %s · 补图 %d 张"
            % (_fmt_util(layout.original_utilization), layout.filler_packed_count))
    summary_rows.append(("利用率", "　".join(util_value_parts)))
    # 卷内空档：如果空档很小（<1%），不展示，避免噪音
    if layout.rolls:
        ratio = (layout.interior_free_area_cm2 /
                 max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
        if ratio >= 0.01:
            summary_rows.append(("卷内空档", "%.2f㎡（%.1f%%）　整体利用率 <b>%s</b>"
                                 % (layout.interior_free_area_cm2 / 10000.0, ratio * 100,
                                    _fmt_util(layout.overall_utilization))))
    if getattr(layout, "pattern_source", ""):
        summary_rows.append(("方案来源", layout.pattern_source))
    summary_rows.append(("张数核对", count_text))
    h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s;margin-bottom:14px;'>" % css_table)
    label_style = css_td + "color:#475569;white-space:nowrap;"
    for idx, (k, v) in enumerate(summary_rows):
        row_bg = "#f7f9fc" if idx % 2 else "#ffffff"
        h.append("<tr><td align='center' valign='middle' style='%s' bgcolor='#edf3fa'>%s</td>"
                 "<td valign='middle' style='%s' bgcolor='%s'>%s</td></tr>"
                 % (label_style, k, css_td, row_bg, v))
    h.append("</table>")

    # ---- 补图建议区 ----
    plan = plan_fillers(layout) if layout.overall_utilization < UTIL_TARGET else None
    tail_cm = layout.tail_available_cm
    has_tail = tail_cm >= 5.0 and layout.roll_width_cm > 0

    if plan is not None or has_tail:
        h.append("<h3 style='margin:16px 0 6px 0;color:#b26a00;font-size:11pt;'>"
                 "补图建议</h3>")

        if plan is not None:
            # 一句话摘要：当前 → 补满空档可达的最优利用率
            tail_note = ""
            if not plan.reaches_target and has_tail:
                tail_note = "；卷尾还剩 %s，补完空档可排到卷尾延长用布" % _fmt_len(tail_cm)
            if plan.specs:
                gain = (plan.projected_utilization - plan.utilization) * 100
                h.append("<div style='margin-bottom:4px;'>"
                         "当前 <b>%s</b>，补满卷内空档可达 <b>%s</b>"
                         "（提升 %.1f 个百分点%s）。</div>"
                         % (_fmt_util(plan.utilization),
                            _fmt_util(plan.projected_utilization), gain, tail_note))
                if not plan.batch_can_fill:
                    h.append("<div style='margin-bottom:2px;color:#b26a00;'>"
                             "本批图最窄 %s，放不进现有空档，需另补窄幅图稿。</div>"
                             % _fmt_len(plan.min_artwork_side_cm))
                # 合并同类尺寸，竖版每条一行
                spec_counts: dict = {}
                for s in plan.specs:
                    spec_counts[(s.w_cm, s.h_cm)] = spec_counts.get((s.w_cm, s.h_cm), 0) + 1
                h.append("<div style='margin:4px 0 2px 0;'><b>建议补图：</b></div>")
                h.append("<ul style='margin:2px 0 6px 0 16px;padding:0;'>")
                for key, cnt in spec_counts.items():
                    h.append("<li style='margin:1px 0;'>%.1f×%.1f cm — <b>%d 张</b></li>"
                             % (key[0], key[1], cnt))
                h.append("</ul>")
                h.append("<div style='margin-bottom:2px;'>"
                         "按以上尺寸补入，预计利用率 <b>%s</b>。</div>"
                         % _fmt_util(plan.projected_utilization))
            elif plan.hole_area_cm2 > 0:
                h.append("<div style='margin-bottom:2px;'>当前 <b>%s</b>；"
                         "可补空档 %.2f㎡，但形状放不进补图。</div>"
                         % (_fmt_util(plan.utilization), plan.hole_area_cm2 / 10000.0))
            else:
                h.append("<div style='margin-bottom:2px;'>当前 <b>%s</b>；"
                         "卷内没有 ≥5cm 的可补空档，补图无法提升利用率。</div>"
                         % _fmt_util(plan.utilization))

            if plan.specs and not plan.reaches_target:
                h.append("<div style='margin-bottom:4px;color:#c0392b;'>"
                         "受补图数量/空档形状限制，空档补满约 %s。</div>"
                         % _fmt_util(plan.max_utilization))

        # 卷尾单独提示（仅当上面没提及时）
        if has_tail and plan is None:
            h.append("<div style='margin-top:4px;color:#5b6676;'>"
                     "<b>卷尾</b>还剩 %s（宽 %s，约 %.2f㎡），"
                     "补图可排到卷尾但会延长用布。</div>"
                     % (_fmt_len(tail_cm), _fmt_len(layout.roll_width_cm),
                        layout.roll_width_cm * tail_cm / 10000.0))

    if layout.rolls:
        h.append("<h3 style='margin:16px 0 6px 0;color:#263244;font-size:11pt;'>%s</h3>"
                 % ("每页情况" if layout.page_mode else "每卷情况"))
        h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s'>" % css_table)
        if layout.page_mode:
            heads = [("页", "center"), ("张数", "center"), ("用布", "center"),
                     ("空档", "center"), ("利用率", "center")]
        else:
            heads = [("卷", "center"), ("张数", "center"), ("用布", "center"),
                     ("空档", "center"), ("利用率", "center")]
        h.append("<tr>%s</tr>" % "".join(
            "<td %s>%s</td>" % (cell(a, header=True), t) for t, a in heads))
        for i, r in enumerate(layout.rolls):
            striped = bool(i % 2)
            if layout.page_mode:
                h.append("<tr><td %s>%d</td><td %s>%d</td>"
                         "<td %s>%s</td><td %s>%.1f%%</td>"
                         "<td %s><b>%s</b></td></tr>"
                         % (cell("center", striped), r.index, cell("center", striped), len(r.placements),
                            cell("center", striped), _fmt_len(r.used_length_cm),
                            cell("center", striped), r.interior_free_ratio * 100,
                            cell("center", striped), _fmt_util(r.utilization_used)))
                continue
            color = "#b26a00" if r.interior_free_ratio >= 0.05 else "#1e7d32"
            h.append("<tr><td %s>%d</td><td %s>%d</td><td %s>%s</td>"
                     "<td %s>%.1f%%</td>"
                     "<td %s><b><font color='%s'>%s</font></b></td></tr>"
                     % (cell("center", striped), r.index, cell("center", striped), len(r.placements),
                        cell("center", striped), _fmt_len(r.used_length_cm),
                        cell("center", striped), r.interior_free_ratio * 100,
                        cell("center", striped), color,
                        _fmt_util(r.utilization_used)))
        h.append("</table>")
        h.append("<div style='color:#7a8595;font-size:8.5pt;margin:6px 0 0 0;'>"
                 "利用率 = 图稿面积 ÷（卷宽 × 实际用布），卷尾不计入；空档 = 图间可补空间。</div>")

    if layout.unplaced:
        single = getattr(layout, "single_roll", False)
        title = "未排入清单（本卷已排满，留待下一卷）" if single else "未排入清单（请勿多打）"
        h.append("<h3 style='margin:16px 0 6px 0;color:#c0392b;font-size:11pt;'>%s</h3>" % title)
        h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s'>" % css_table)
        h.append("<tr><td %s>编号</td><td %s>文件名</td>"
                 "<td %s>实际尺寸</td><td %s>原因</td></tr>"
                 % (cell("center", header=True), cell(header=True),
                    cell("center", header=True), cell(header=True)))
        for i, it in enumerate(layout.unplaced):
            striped = bool(i % 2)
            reason = unplaced_reason(it, layout)
            h.append("<tr><td %s>#%d</td><td %s>%s</td>"
                     "<td %s>%.1f×%.1f mm</td><td %s>%s</td></tr>"
                     % (cell("center", striped), it.index, cell("left", striped),
                        esc(("[补图] " if it.index in layout.filler_indices else "") + it.filename),
                        cell("center", striped), it.actual_w_cm * 10, it.actual_h_cm * 10,
                        cell("left", striped), reason))
        h.append("</table>")

    if layout.excluded:
        h.append("<h3 style='margin:16px 0 6px 0;color:#c0392b;font-size:11pt;'>尺寸校验未通过 / 已排除</h3>")
        h.append("<ul style='margin:4px 0 10px 20px;color:#7a3b2e;'>")
        for it in layout.excluded:
            h.append("<li>#%d %s：%s</li>"
                     % (it.index, esc(it.filename), esc(it.exclude_reason or it.mismatch_detail)))
        h.append("</ul>")

    all_warnings = _warning_summary(layout, scan)
    if all_warnings:
        h.append("<h3 style='margin:16px 0 6px 0;color:#8a5a00;font-size:11pt;'>注意事项</h3>")
        for w in all_warnings:
            h.append("<p style='margin:4px 0;color:#805000;'>• %s</p>" % esc(w))

    if export_result is not None:
        h.append("<h3 style='margin:16px 0 6px 0;color:#263244;font-size:11pt;'>导出文件 / 分段说明</h3>")
        h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s'>" % css_table)
        h.append("<tr><td %s>文件</td><td %s>卷/段</td>"
                 "<td %s>像素</td><td %s>大小</td>"
                 "<td %s>备注</td></tr>"
                 % (cell(header=True), cell("center", header=True),
                    cell("center", header=True), cell("center", header=True),
                    cell(header=True)))
        unit_name = "页" if layout.page_mode else "卷"
        for i, f in enumerate(export_result.files):
            striped = bool(i % 2)
            note = "切割线经过图稿，请留意拼接" if f.cut_through_image else ""
            seg_text = ("%s%d" % (unit_name, f.roll_index) if f.segment_count == 1
                        else "%s%d / 第%d段（共%d段）"
                        % (unit_name, f.roll_index, f.segment_index, f.segment_count))
            h.append("<tr><td %s>%s</td><td %s>%s</td>"
                     "<td %s>%d×%d</td><td %s>%.2f GB</td>"
                     "<td %s>%s</td></tr>"
                     % (cell("left", striped), esc(f.path.name), cell("center", striped),
                        seg_text,
                        cell("center", striped), f.width_px, f.height_px,
                        cell("center", striped), f.size_bytes / 1e9,
                        cell("left", striped), note))
        h.append("</table>")
        total = sum(f.size_bytes for f in export_result.files)
        h.append("<div style='color:#7a8595;font-size:8.5pt;margin:6px 0 10px 0;'>"
                 "合计 %d 个文件，%.2f GB。每个%s导出一个文件，单文件上限 4GB；"
                 "压缩导出按压缩后大小估算，超过上限才在空档处切分。</div>"
                 % (len(export_result.files), total / 1e9, unit_name))
        if export_result.warnings:
            h.append("<ul style='margin:4px 0 10px 20px;color:#8a5a00;'>")
            for w in export_result.warnings:
                h.append("<li>%s</li>" % esc(w))
            h.append("</ul>")

    h.append("<div style='color:#9aa4b2;font-size:8.5pt;margin-top:16px;'>"
             "明细请点「排版明细…」；导出时同时生成文本报表。</div>")
    h.append("</body></html>")
    result = "".join(h)
    return result


def write_report(layout: LayoutResult, path: Path, scan: Optional[ScanResult] = None,
                 export_result: Optional[ExportResult] = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_report_text(layout, scan, export_result), encoding="utf-8-sig")
    return path
