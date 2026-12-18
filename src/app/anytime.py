# -*- coding: utf-8 -*-
"""自动多轮试排，停滞或超时后保留最佳完整方案。"""
from dataclasses import replace
import random
import time

from .models import UTIL_TARGET
from .packer import build_layout


def _round_scan(scan, index):
    items = list(scan.items)
    if index:
        random.Random(20261127 + index).shuffle(items)
    return replace(scan, items=items)


def search_until_stopped(scan, width, length, gap, single_roll, stop_event,
                         build=build_layout, on_best=None, on_progress=None,
                         on_error=None, stagnant_rounds=2, max_search_sec=600,
                         clock=time.monotonic,
                         budgets=(130.0, 15.0), max_rounds=0, prepared=None):
    """深搜后扰动图序，达到目标或停滞时自适应停止并保留最佳方案。

    预算在轮次之间检查；单次 build 不可中断，因此不是严格墙钟上限。
    """
    started = clock()
    best = None
    best_key = None
    round_no = 0
    stagnant = 0
    while best is None or not stop_event.is_set():
        elapsed = clock() - started
        remaining = max_search_sec - elapsed
        if best is not None and (remaining <= 1.0 or stop_event.is_set()):
            break
        round_budget = budgets[min(round_no, len(budgets) - 1)]
        if remaining > 0:
            # 留 10% 余量防止 build_layout 阶段越过 deadline 导致总时长超出上限，
            # 同时把首轮做大（130s），剩余时间给 1-2 轮扰动以覆盖不同图序。
            round_budget = min(round_budget, max(2.0, remaining * 0.9))
        trial_scan = _round_scan(scan, round_no)
        round_no += 1
        if on_progress:
            on_progress('自动搜索：第 %d 轮（预算 %.0f 秒），连续 %d 轮未改进'
                        % (round_no, round_budget, stagnant))
        build_kwargs = {}
        if round_no > 1:
            # 扰动轮严格按本轮 deadline 收口，禁止独立预算池把 15/20 秒
            # 拖成 85~110 秒；首轮保持原有深挖行为不变。
            build_kwargs['strict_budget'] = True
        try:
            result = prepared(round_no - 1, round_budget) if prepared and round_no > 1 else None
            if result is None:
                result = build(trial_scan, width, length, gap, budget_sec=round_budget,
                               single_roll=single_roll, **build_kwargs)
        except Exception as exc:
            if best is None:
                raise
            if on_error:
                on_error(str(exc))
            break
        if single_roll:
            key = (-result.packed_count, -result.packed_area_cm2, result.total_used_length_cm)
        elif result.page_mode:
            from .pages import _page_material_cm, _page_quality_key
            # With every item placed, tiny orientation/rounding differences in
            # the summed area must not outweigh the quality of the pages.
            # 先用真实物料长度比较：末页只放少量图时逐页利用率很差，但用布
            # 更省，不能因此被逐页利用率更高的方案挤掉。
            area_key = -result.packed_area_cm2 if result.unplaced else 0.0
            key = (len(result.unplaced), area_key,
                   len(result.rolls), _page_material_cm(result.rolls),
                   *_page_quality_key(result.rolls))
        else:
            key = (len(result.unplaced), -result.packed_area_cm2,
                   result.total_used_length_cm, len(result.rolls))
        if best_key is None or key < best_key:
            best_key = key
            best = replace(result, elapsed_sec=clock() - started)
            stagnant = 0
            if on_best:
                on_best(best)
        else:
            stagnant += 1
        if stop_event.is_set():
            break
        if max_rounds and round_no >= max_rounds:
            if on_progress:
                on_progress('自动结束：已完成首轮深挖 + %d 轮扰动，采用最佳方案'
                            % (round_no - 1))
            break
        if clock() - started >= max_search_sec:
            if on_progress:
                on_progress('自动结束：达到搜索时间上限，采用已找到的最佳方案')
            break
        limit = stagnant_rounds if best.overall_utilization >= UTIL_TARGET else stagnant_rounds * 2
        if stagnant_rounds and stagnant >= limit and not best.unplaced:
            if on_progress:
                on_progress('自动结束：连续 %d 轮未改进，利用率 %.1f%%，采用最佳方案'
                            % (stagnant, best.overall_utilization * 100))
            break
    return replace(best, elapsed_sec=clock() - started)
