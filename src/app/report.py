# -*- coding: utf-8 -*-
"""排版/导出报表（界面 HTML 与导出文本）。"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .models import UTIL_TARGET, ExportResult, LayoutResult, ScanResult
from .packer import plan_fillers


def _fmt_util(v: float) -> str:
    return "%.1f%%" % (v * 100.0)


def unplaced_reason(it, layout: "LayoutResult") -> str:
    """未排入原因：单图本身超卷面，还是卷面已无匹配空档。"""
    if layout.page_mode:
        return "未能放入任何页面（尺寸或页面空档不足）"
    if it.index in layout.filler_indices:
        return "补图未能放入现有卷内空档"
    short_ = min(it.actual_w_cm, it.actual_h_cm)
    long_ = max(it.actual_w_cm, it.actual_h_cm)
    if short_ > layout.roll_width_cm or long_ > layout.roll_length_cm:
        return "单图超出卷面（超过卷宽或卷长）"
    if getattr(layout, "single_roll", False):
        return "本卷已排满，留待下一卷（可点击「新窗口排剩余图稿」接着排）"
    return "卷面已无合适空档（长宽组合排不进）"


def _fmt_len(cm: float) -> str:
    return "%.0f mm" % (cm * 10.0)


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
    if layout.rolls:
        hole = layout.hole_area_cm2
        fill = layout.fillable_hole_area_cm2
        if hole > 0:
            if fill <= hole * 0.02:
                lw, lh = layout.largest_hole_cm
                add("  空档可回填性：无可回填空档（最大空档 %.1f×%.1f cm，"
                    "本批图稿没有一种朝向能放进去；不是排法没优化，而是放不下）。"
                    % (lw, lh))
            else:
                add("  空档可回填性：可回填 %.2f㎡，窄条空档 %.2f㎡（窄于最窄图 %s，放不进）。"
                    % (fill / 10000.0, (hole - fill) / 10000.0,
                       _fmt_len(layout.min_artwork_side_cm)))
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
    add("  排版耗时：%.1f 秒" % layout.elapsed_sec)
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
        if plan is not None:
            add("【95% 利用率诊断】")
            add("  当前利用率 %s，目标 95%%；仅靠重排需把用布缩短 %s（缩短到 %s）"
                % (_fmt_util(plan.utilization), _fmt_len(plan.shortfall_cm),
                   _fmt_len(plan.target_length_cm)))
            add("  卷内可补空档 %.2f㎡，补到 95%% 还差 %.2f㎡"
                % (plan.hole_area_cm2 / 10000.0, plan.needed_area_cm2 / 10000.0))
            if not plan.batch_can_fill:
                add("  本批图稿（最窄 %s）的长宽组合都放不进现有空档，需要另补窄幅图稿"
                    % _fmt_len(plan.min_artwork_side_cm))
            if plan.specs:
                add("  建议补图尺寸（只填卷内空档、不增加用布；可旋转 90°）：")
                for s in plan.specs:
                    add("    %s" % s.text)
                add("  按以上尺寸补入后预计利用率 %s%s"
                    % (_fmt_util(plan.projected_utilization),
                       "（达到 95%）" if plan.reaches_target else "，仍未达到 95%"))
            else:
                add("  卷内没有 ≥5cm 的可补空档，无法通过补图达标")
            if not plan.reaches_target:
                add("  补满所有可补空档最高 %s：本批在当前用布内无法达到 95%%"
                    % _fmt_util(plan.max_utilization))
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
            add("【未排入清单】本卷已排满，以下 %d 张留待下一卷（可点击「新窗口排剩余图稿」接着排）："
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
        if len(layout.rolls) > 1:
            # 多页：每行一页利用率
            util_lines = ["第 %d 页：<b>%s</b>" % (r.index, _fmt_util(r.utilization_used))
                          for r in layout.rolls]
            summary_rows.append(("利用率", "<br>".join(util_lines)))
        else:
            summary_rows.append(("利用率", "<b>%s</b>" % _fmt_util(layout.overall_utilization)))
    else:
        summary_rows.append(("利用率", "<b>%s</b>" % _fmt_util(layout.overall_utilization)))
    if layout.rolls:
        hole = layout.hole_area_cm2
        fill = layout.fillable_hole_area_cm2
        if hole > 0:
            if fill <= hole * 0.02:
                lw, lh = layout.largest_hole_cm
                summary_rows.append((
                    "空档可回填性",
                    "无（最大空档 %.1f×%.1f cm，放不进任何图稿）"
                    % (lw, lh)))
            else:
                summary_rows.append((
                    "空档可回填性",
                    "可回填 %.2f㎡；窄条 %.2f㎡（窄于最窄图 %s）"
                    % (fill / 10000.0, (hole - fill) / 10000.0,
                       _fmt_len(layout.min_artwork_side_cm))))
    if layout.original_utilization is not None:
        summary_rows += [("原图排版利用率", _fmt_util(layout.original_utilization)),
                         ("补图", "%d 张（已排 %d，未排 %d）" %
                          (layout.filler_count, layout.filler_packed_count,
                           layout.filler_count - layout.filler_packed_count))]
    if layout.geom_bound_length_cm > 0:
        summary_rows += [
            ("纯面积极限（不可达）", "%s" % _fmt_len(layout.area_bound_length_cm)),
            ("当前比纯面积极限多", "%s" % _fmt_len(
                max(0.0, layout.total_used_length_cm - layout.area_bound_length_cm))),
        ]
    if layout.rolls:
        ratio = (layout.interior_free_area_cm2 /
                 max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
        summary_rows += [
            ("卷内空档", "%.2f㎡（%.1f%%）"
             % (layout.interior_free_area_cm2 / 10000.0, ratio * 100)),
            ("卷尾剩余（不计利用率）", "%s" % _fmt_len(layout.tail_available_cm)),
        ]
    summary_rows.append(("张数核对", count_text))
    h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s;margin-bottom:14px;'>" % css_table)
    label_cell = css_td + "color:#5b6676;width:36%;"
    for idx, (k, v) in enumerate(summary_rows):
        row_bg = "#f7f9fc" if idx % 2 else "#ffffff"
        h.append("<tr><td %s>%s</td><td %s>%s</td></tr>"
                 % (label_cell + " bgcolor='#f4f7fb'", k,
                    "style='%s' bgcolor='%s'" % (css_td, row_bg), v))
    h.append("</table>")

    if layout.overall_utilization < UTIL_TARGET:
        plan = plan_fillers(layout)
        if plan is not None:
            h.append("<h3 style='margin:16px 0 6px 0;color:#b26a00;font-size:11pt;'>"
                     "95% 利用率目标</h3>")
            h.append("<div style='margin-bottom:4px;'>当前 <b>%s</b>，目标 95%%：纯重排需缩短用布 "
                     "<b>%s</b>（至 %s）；现有空档 %.2f㎡，补图还差 <b>%.2f㎡</b>。</div>"
                     % (_fmt_util(plan.utilization), _fmt_len(plan.shortfall_cm),
                        _fmt_len(plan.target_length_cm),
                        plan.hole_area_cm2 / 10000.0, plan.needed_area_cm2 / 10000.0))
            if not plan.batch_can_fill:
                h.append("<div style='margin-bottom:4px;color:#b26a00;'>本批最窄 %s，"
                         "放不进现有空档，需另补窄幅图稿。</div>"
                         % _fmt_len(plan.min_artwork_side_cm))
            if plan.specs:
                h.append("<div style='margin-bottom:2px;'>建议补图尺寸（填入空档、不加用布；"
                         "可旋转 90°）：</div>")
                h.append("<ul style='margin:2px 0 6px 20px;'>")
                for s in plan.specs:
                    h.append("<li>%s</li>" % esc(s.text))
                h.append("</ul>")
                h.append("<div style='margin-bottom:4px;'>预计利用率 <b>%s</b>%s</div>"
                         % (_fmt_util(plan.projected_utilization),
                            "（达到 95%）" if plan.reaches_target else "，仍未达到 95%"))
            else:
                h.append("<div style='margin-bottom:4px;'>无 ≥5cm 可补空档，补图无法达标。</div>")
            if not plan.reaches_target:
                h.append("<div style='margin-bottom:4px;color:#c0392b;'>空档补满最高 %s，"
                         "仍达不到 95%%。</div>"
                         % _fmt_util(plan.max_utilization))

    if layout.rolls:
        h.append("<h3 style='margin:16px 0 6px 0;color:#263244;font-size:11pt;'>%s</h3>"
                 % ("每页情况" if layout.page_mode else "每卷情况"))
        h.append("<table cellspacing='1' cellpadding='0' bgcolor='#edf1f6' style='%s'>" % css_table)
        if layout.page_mode:
            heads = [("页", "center"), ("张数", "center"), ("用布", "center"),
                     ("空档", "center"), ("卷尾", "center"),
                     ("理想", "center"), ("利用率", "center")]
        else:
            heads = [("卷", "center"), ("张数", "center"), ("用布", "center"),
                     ("空档", "center"), ("卷尾", "center"),
                     ("理想", "center"), ("利用率", "center"), ("占卷长", "center")]
        h.append("<tr>%s</tr>" % "".join(
            "<td %s>%s</td>" % (cell(a, header=True), t) for t, a in heads))
        for i, r in enumerate(layout.rolls):
            striped = bool(i % 2)
            if layout.page_mode:
                last = (i == len(layout.rolls) - 1)
                cap_cm = layout.roll_length_cm if last else r.max_length_cm
                remain_cm = max(0.0, cap_cm - r.used_length_cm)
                h.append("<tr><td %s>%d</td><td %s>%d</td>"
                         "<td %s>%s</td><td %s>%.1f%%</td>"
                         "<td %s>%s</td><td %s>%s</td>"
                         "<td %s><b>%s</b></td></tr>"
                         % (cell("center", striped), r.index, cell("center", striped), len(r.placements),
                            cell("center", striped), _fmt_len(r.used_length_cm),
                            cell("center", striped), r.interior_free_ratio * 100,
                            cell("center", striped), _fmt_len(remain_cm),
                            cell("center", striped), _fmt_len(r.min_length_cm),
                            cell("center", striped), _fmt_util(r.utilization_used)))
                continue
            color = "#b26a00" if r.interior_free_ratio >= 0.05 else "#1e7d32"
            h.append("<tr><td %s>%d</td><td %s>%d</td><td %s>%s</td>"
                     "<td %s>%.1f%%</td><td %s>%s</td>"
                     "<td %s>%s</td>"
                     "<td %s><b><font color='%s'>%s</font></b></td><td %s>%s</td></tr>"
                     % (cell("center", striped), r.index, cell("center", striped), len(r.placements),
                        cell("center", striped), _fmt_len(r.used_length_cm),
                        cell("center", striped), r.interior_free_ratio * 100,
                        cell("center", striped), _fmt_len(r.remaining_length_cm),
                        cell("center", striped), _fmt_len(r.min_length_cm),
                        cell("center", striped), color,
                        _fmt_util(r.utilization_used), cell("center", striped),
                        _fmt_util(r.utilization_full)))
        h.append("</table>")
        if layout.page_mode:
            h.append("<div style='color:#7a8595;font-size:8.5pt;margin:6px 0 0 0;'>"
                     "利用率 = 图稿面积 ÷（卷宽 × 实际用布），卷尾不计入；理想 = 纯面积极限。</div>")
        else:
            h.append("<div style='color:#7a8595;font-size:8.5pt;margin:6px 0 0 0;'>"
                     "利用率 = 排入面积 ÷（卷宽 × 实际用布），卷尾不计入；"
                     "「占卷长」= 实际用布 ÷ 设定卷长，仅作参考。</div>")

    if layout.suggestions:
        h.append("<h3 style='margin:16px 0 6px 0;color:#b26a00;font-size:11pt;'>卷内空档补图建议（不含卷尾）</h3>")
        h.append("<div style='color:#7a8595;font-size:8.5pt;margin-bottom:4px;'>"
                 "仅统计图间空档（不含卷尾）；以下尺寸可补图，可旋转 90°，也可上传补图填入。</div>")
        h.append("<ul style='margin:4px 0 10px 20px;'>")
        for s in layout.suggestions:
            h.append("<li>第 %d 卷：<b>%s</b></li>" % (s.roll_index, esc(s.text)))
        h.append("</ul>")

    tail_cm = layout.tail_available_cm
    if tail_cm >= 5.0 and layout.roll_width_cm > 0:
        h.append("<h3 style='margin:16px 0 6px 0;color:#b26a00;font-size:11pt;'>卷尾可用空间</h3>")
        h.append("<div style='color:#5b6676;font-size:9pt;margin-bottom:6px;'>"
                 "卷尾还剩约 <b>%s</b>（宽 %s，约 %.2f㎡）。卷内空档放不下的补图可排到卷尾，"
                 "但会延长实际用布，利用率按新的用布重算。</div>"
                 % (_fmt_len(tail_cm), _fmt_len(layout.roll_width_cm),
                    layout.roll_width_cm * tail_cm / 10000.0))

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

    item_warnings = []
    for it in layout.items:
        for w in it.warnings:
            if w.startswith("尺寸校验：命名") and not it.mismatch:
                continue
            item_warnings.append("#%d %s：%s" % (it.index, it.filename, w))
    all_warnings = _uniq((scan.warnings if scan else []) + layout.warnings + item_warnings)
    if all_warnings:
        h.append("<h3 style='margin:16px 0 6px 0;color:#8a5a00;font-size:11pt;'>告警</h3>"
                 "<ul style='margin:4px 0 10px 20px;color:#8a5a00;'>")
        for w in all_warnings:
            h.append("<li>%s</li>" % esc(w))
        h.append("</ul>")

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
