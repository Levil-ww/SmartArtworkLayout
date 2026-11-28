# -*- coding: utf-8 -*-
"""排版/导出报表（界面 HTML 与导出文本）。"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .models import ExportResult, LayoutResult, ScanResult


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
        return "本卷已排满，留待下一卷（可导出剩余清单接着排）"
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
        add("  模式：单卷模式（只排当前这一卷，其余图稿留待下一卷）")
    add("")
    add("【汇总】")
    add("  识别图稿：%d 张" % len(layout.items))
    add("  已排入：  %d 张" % layout.packed_count)
    add("  未排入：  %d 张" % len(layout.unplaced))
    add("  已排除：  %d 张" % len(layout.excluded))
    add(("  页数：    %d 页" if layout.page_mode else "  卷数：    %d 卷") % len(layout.rolls))
    if layout.page_mode:
        add("  整卷页面利用率：%s" % _fmt_util(layout.packed_area_cm2 / max(1.0, layout.roll_width_cm * sum(r.max_length_cm for r in layout.rolls))))
    add("  综合利用率（按实际用布）：%s" % _fmt_util(layout.overall_utilization))
    upper = layout.reachable_utilization
    if upper is not None:
        add("  有效排布宽度（按高度平均）：%s / 卷宽 %s"
            % (_fmt_len(layout.effective_width_cm), _fmt_len(layout.roll_width_cm)))
        add("  参考有效宽度占比（占卷宽，未计竖向间距，仅为参考、非可达值）：%s"
            % _fmt_util(upper))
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
        add("  原图排版利用率：%s；补图 %d 张，已排 %d 张，未排 %d 张" %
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
        add("  卷尾剩余（不计入利用率）：%s" % _fmt_len(layout.tail_length_cm))
    add("  排版耗时：%.1f 秒" % layout.elapsed_sec)
    if scan is not None:
        add("  文件夹标注：%s" % scan.folder_note)
        if scan.expected_count is not None:
            ok = scan.expected_count == layout.packed_count - layout.filler_packed_count
            add("  张数核对：标注 %d 张，已排 %d 张 -> %s"
                % (scan.expected_count, layout.packed_count - layout.filler_packed_count,
                   "一致" if ok else "不一致，请确认"))
    add("")

    add("【每页情况】" if layout.page_mode else "【每卷情况】")
    for r in layout.rolls:
        if layout.page_mode:
            add("  第 %d 页：%d 张，页面长度 %s，页面利用率 %s，实际用布利用率 %s" % (r.index, len(r.placements), _fmt_len(r.max_length_cm), _fmt_util(r.utilization_full), _fmt_util(r.utilization_used)))
            continue
        add("  第 %d 卷：%d 张，用布 %s / %.0f mm，卷内空档 %.1f%%，卷尾剩余 %s，"
            "卷内利用率（按实际用布）%s，占卷长上限比 %s，纯面积极限 %s"
            % (r.index, len(r.placements), _fmt_len(r.used_length_cm),
               r.max_length_cm * 10, r.interior_free_ratio * 100,
               _fmt_len(r.remaining_length_cm),
               _fmt_util(r.utilization_used),
               _fmt_util(r.utilization_full), _fmt_len(r.min_length_cm)))
    if layout.rolls and not layout.page_mode:
        add("  说明：卷内利用率 = 排入面积 ÷（卷宽 × 实际用布）；卷尾未用部分不计入，"
            "可按需留作他用。「占卷长上限比」只反映实际用布占设定卷长的比例，"
            "卷长设得越大该值越低，不代表排得松。")
    if not layout.rolls:
        add("  （无）")
    add("")

    if layout.unplaced:
        if getattr(layout, "single_roll", False):
            add("【未排入清单】本卷已排满，以下 %d 张留待下一卷（可导出剩余清单接着排）："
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

    if export_result is not None:
        add("【导出文件】")
        for f in export_result.files:
            add("  %s" % f.path.name)
            add("      第 %d 卷 第 %d/%d 段，%d×%d 像素，%.2f GB%s"
                % (f.roll_index, f.segment_index, f.segment_count,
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
    css_td = "padding:4px 8px;border-bottom:1px solid #e3e6ea;"
    css_th = "padding:5px 8px;border-bottom:1px solid #c9ced6;background:#f2f4f7;text-align:left;"

    h: List[str] = []
    h.append("<html><body style='font-family:Microsoft YaHei UI, Microsoft YaHei; font-size:9pt; color:#222;'>")
    h.append("<h2 style='margin:0 0 4px 0;'>排版结果</h2>")
    h.append("<div style='color:#666;margin-bottom:10px;'>%s　批次：%s</div>"
             % (datetime.now().strftime("%Y-%m-%d %H:%M"), esc(layout.folder.name)))
    h.append("<div style='color:#666;margin-bottom:10px;'>卷宽 %.0f mm　卷长 %.0f mm　间距 %.1f mm　输出 150dpi%s</div>"
             % (layout.roll_width_cm * 10, layout.roll_length_cm * 10, layout.gap_cm * 10,
                "　<b style='color:#2563eb'>单卷模式（只排当前这一卷）</b>"
                if getattr(layout, "single_roll", False) else ""))

    count_text = "文件夹未标注张数"
    if scan is not None and scan.expected_count is not None:
        count_text = "标注 %d / 已排 %d %s" % (
            scan.expected_count, layout.packed_count - layout.filler_packed_count,
            "✔" if scan.expected_count == layout.packed_count - layout.filler_packed_count else "✘ 不一致")
    summary_rows = [
        ("识别图稿", "%d 张" % len(layout.items)),
        ("已排入", "%d 张" % layout.packed_count),
        ("未排入", "<b style='color:#c0392b;'>%d 张</b>" % len(layout.unplaced)),
        ("卷数", "<b>%d 卷</b>" % len(layout.rolls)),
        ("实际用布", "%s" % _fmt_len(layout.total_used_length_cm)),
        ("综合利用率", "<b>%s</b>" % _fmt_util(layout.overall_utilization)),
    ]
    if layout.page_mode:
        summary_rows[3] = ("页数", "%d 页" % len(layout.rolls))
        summary_rows.append(("整卷页面利用率", _fmt_util(layout.packed_area_cm2 / max(1.0, layout.roll_width_cm * sum(r.max_length_cm for r in layout.rolls)))))
    reach = layout.reachable_utilization
    if reach is not None:
        reach_text = "%s（有效排布宽度 %s / %s；占卷宽，仅为参考、非可达值）" % (
            _fmt_util(reach), _fmt_len(layout.effective_width_cm),
            _fmt_len(layout.roll_width_cm))
        summary_rows.append(("参考有效宽度占比", reach_text))
        hole = layout.hole_area_cm2
        fill = layout.fillable_hole_area_cm2
        if hole > 0:
            if fill <= hole * 0.02:
                lw, lh = layout.largest_hole_cm
                summary_rows.append((
                    "空档可回填性",
                    "无可回填空档（最大空档 %.1f×%.1f cm，放不进本批任何图稿）"
                    % (lw, lh)))
            else:
                summary_rows.append((
                    "空档可回填性",
                    "可回填 %.2f㎡；窄条 %.2f㎡（窄于最窄图 %s，放不进）"
                    % (fill / 10000.0, (hole - fill) / 10000.0,
                       _fmt_len(layout.min_artwork_side_cm))))
    if layout.original_utilization is not None:
        summary_rows += [("原图排版利用率", _fmt_util(layout.original_utilization)),
                         ("补图", "%d 张，已排 %d 张，未排 %d 张" %
                          (layout.filler_count, layout.filler_packed_count,
                           layout.filler_count - layout.filler_packed_count))]
    if layout.geom_bound_length_cm > 0:
        summary_rows += [
            ("纯面积极限（忽略图宽与间距，不可达）", "%s" % _fmt_len(layout.area_bound_length_cm)),
            ("当前比纯面积极限多", "%s" % _fmt_len(
                max(0.0, layout.total_used_length_cm - layout.area_bound_length_cm))),
        ]
    if layout.rolls:
        ratio = (layout.interior_free_area_cm2 /
                 max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
        summary_rows += [
            ("卷内空档（不含卷尾）", "%.2f㎡（%.1f%%）"
             % (layout.interior_free_area_cm2 / 10000.0, ratio * 100)),
            ("卷尾剩余（不计入利用率）", "%s" % _fmt_len(layout.tail_length_cm)),
        ]
    summary_rows.append(("张数核对", count_text))
    h.append("<table cellspacing='0' cellpadding='0' style='border-collapse:collapse;margin-bottom:10px;width:100%;'>")
    for k, v in summary_rows:
        h.append("<tr><td style='%s;color:#5b6676;width:34%%;'>%s</td>"
                 "<td style='%s'>%s</td></tr>" % (css_td, k, css_td, v))
    h.append("</table>")

    if layout.rolls:
        h.append("<h3 style='margin:12px 0 4px 0;'>%s</h3>" % ("每页情况" if layout.page_mode else "每卷情况"))
        h.append("<table cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>")
        h.append("<tr><th style='%s'>卷</th><th style='%s'>张数</th><th style='%s'>用布长度</th>"
                 "<th style='%s'>卷内空档</th><th style='%s'>卷尾剩余</th>"
                 "<th style='%s'>纯面积极限（理想）</th>"
                 "<th style='%s'>卷内利用率（按实际用布）</th>"
                 "<th style='%s'>占卷长上限比</th></tr>"
                 % (css_th, css_th, css_th, css_th, css_th, css_th, css_th, css_th))
        for r in layout.rolls:
            if layout.page_mode:
                h.append("<tr><td style='%s'>第 %d 页</td><td style='%s'>%d</td><td style='%s'>%s / %s</td><td style='%s'>%.1f%%</td><td style='%s'>%s</td><td style='%s'>%s</td><td style='%s'>%s</td><td style='%s'>%s</td></tr>" % (css_td, r.index, css_td, len(r.placements), css_td, _fmt_len(r.used_length_cm), _fmt_len(r.max_length_cm), css_td, r.interior_free_ratio * 100, css_td, _fmt_len(r.remaining_length_cm), css_td, _fmt_len(r.min_length_cm), css_td, _fmt_util(r.utilization_used), css_td, _fmt_util(r.utilization_full)))
                continue
            color = "#b26a00" if r.interior_free_ratio >= 0.05 else "#1e7d32"
            h.append("<tr><td style='%s'>第 %d 卷</td><td style='%s'>%d</td><td style='%s'>%s</td>"
                     "<td style='%s'>%.1f%%</td><td style='%s'>%s</td>"
                     "<td style='%s'>%s</td>"
                     "<td style='%s;color:%s'><b>%s</b></td><td style='%s'>%s</td></tr>"
                     % (css_td, r.index, css_td, len(r.placements), css_td,
                        _fmt_len(r.used_length_cm), css_td, r.interior_free_ratio * 100,
                        css_td, _fmt_len(r.remaining_length_cm),
                        css_td, _fmt_len(r.min_length_cm),
                        css_td, color,
                        _fmt_util(r.utilization_used), css_td, _fmt_util(r.utilization_full)))
        h.append("</table>")
        if layout.page_mode:
            h.append("<div>最后一列为页面利用率：图稿面积 ÷ 页面完整面积；用布长度列为实际用布 / 页面长度。</div>")
        else:
            h.append("<div style='color:#5b6676;margin:6px 0 0 0;'>"
                 "卷内利用率 = 排入面积 ÷（卷宽 × 实际用布），卷尾未用部分不计入，可按需留作他用；"
                 "「占卷长上限比」只是实际用布占设定卷长的比例，卷长设得越大该值越低，"
                 "不代表排得松。利用率按外接矩形计算。</div>")

    if layout.suggestions:
        h.append("<h3 style='margin:12px 0 4px 0;color:#b26a00;'>卷内空档补图建议（不含卷尾）</h3>")
        h.append("<div style='color:#666;margin-bottom:4px;'>仅统计图与图之间的卷内空档；卷尾剩余不在此列。"
                 "以下尺寸可补图，旋转 90° 也可用；可选择上传补图填入空档。</div>")
        h.append("<ul style='margin:4px 0 8px 20px;'>")
        for s in layout.suggestions:
            h.append("<li>第 %d 卷：<b>%s</b></li>" % (s.roll_index, esc(s.text)))
        h.append("</ul>")

    if layout.unplaced:
        single = getattr(layout, "single_roll", False)
        title = "未排入清单（本卷已排满，留待下一卷）" if single else "未排入清单（请勿多打）"
        h.append("<h3 style='margin:12px 0 4px 0;color:#c0392b;'>%s</h3>" % title)
        h.append("<table cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>")
        h.append("<tr><th style='%s'>编号</th><th style='%s'>文件名</th><th style='%s'>实际尺寸</th><th style='%s'>原因</th></tr>"
                 % (css_th, css_th, css_th, css_th))
        for it in layout.unplaced:
            reason = unplaced_reason(it, layout)
            h.append("<tr><td style='%s'>#%d</td><td style='%s'>%s</td><td style='%s'>%.1f×%.1f mm</td><td style='%s'>%s</td></tr>"
                     % (css_td, it.index, css_td, esc(("[补图] " if it.index in layout.filler_indices else "") + it.filename), css_td,
                        it.actual_w_cm * 10, it.actual_h_cm * 10, css_td, reason))
        h.append("</table>")

    if layout.excluded:
        h.append("<h3 style='margin:12px 0 4px 0;color:#c0392b;'>尺寸校验未通过 / 已排除</h3>")
        h.append("<ul style='margin:4px 0 8px 20px;'>")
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
        h.append("<h3 style='margin:12px 0 4px 0;'>告警</h3><ul style='margin:4px 0 8px 20px;color:#8a5a00;'>")
        for w in all_warnings:
            h.append("<li>%s</li>" % esc(w))
        h.append("</ul>")

    if export_result is not None:
        h.append("<h3 style='margin:12px 0 4px 0;'>导出文件 / 分段说明</h3>")
        h.append("<table cellspacing='0' cellpadding='0' style='border-collapse:collapse;width:100%;'>")
        h.append("<tr><th style='%s'>文件</th><th style='%s'>卷/段</th><th style='%s'>像素</th><th style='%s'>大小</th><th style='%s'>备注</th></tr>"
                 % (css_th, css_th, css_th, css_th, css_th))
        for f in export_result.files:
            note = "切割线经过图稿，请留意拼接" if f.cut_through_image else ""
            h.append("<tr><td style='%s'>%s</td><td style='%s'>卷%d / 第%d段（共%d段）</td>"
                     "<td style='%s'>%d×%d</td><td style='%s'>%.2f GB</td><td style='%s'>%s</td></tr>"
                     % (css_td, esc(f.path.name), css_td, f.roll_index, f.segment_index,
                        f.segment_count, css_td, f.width_px, f.height_px,
                        css_td, f.size_bytes / 1e9, css_td, note))
        h.append("</table>")
        total = sum(f.size_bytes for f in export_result.files)
        h.append("<div style='color:#666;margin:4px 0 8px 0;'>合计 %d 个文件，%.2f GB。单文件上限按 4GB（原始像素）保守分段，优先在空档处切断。</div>"
                 % (len(export_result.files), total / 1e9))
        if export_result.warnings:
            h.append("<ul style='margin:4px 0 8px 20px;color:#8a5a00;'>")
            for w in export_result.warnings:
                h.append("<li>%s</li>" % esc(w))
            h.append("</ul>")

    h.append("<div style='color:#7a8595;margin-top:12px;'>排版明细请点击界面上的「排版明细…」查看；导出时会同时生成文本报表。</div>")
    h.append("</body></html>")
    result = "".join(h)
    if layout.page_mode:
        result = result.replace("占卷长上限比", "页面利用率").replace(">卷</th>", ">页</th>")
    return result


def write_report(layout: LayoutResult, path: Path, scan: Optional[ScanResult] = None,
                 export_result: Optional[ExportResult] = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_report_text(layout, scan, export_result), encoding="utf-8-sig")
    return path
