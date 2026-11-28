# -*- coding: utf-8 -*-
"""自动多轮试排，停滞或超时后保留最佳完整方案。"""
from dataclasses import replace
import random
import time

from .models import UTIL_TARGET
from .packer import build_layout


def search_until_stopped(scan, width, length, gap, single_roll, stop_event,
                         build=build_layout, on_best=None, on_progress=None,
                         on_error=None, stagnant_rounds=4, max_search_sec=150,
                         clock=time.monotonic,
                         budgets=(3.0, 3.0, 5.0, 10.0, 20.0, 30.0)):
    """自动多轮试排：预算逐轮加大，取最佳完整方案。

    低于 95% 时不再按「连续未改进」提前结束，而是继续加深搜索直到时间上限：
    低利用率往往需要更大预算的卷内拆解重排才能改善。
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
            round_budget = min(round_budget, max(2.0, remaining / 2.5))
        items = list(scan.items)
        if round_no:
            random.Random(20261127 + round_no).shuffle(items)
        trial_scan = replace(scan, items=items)
        round_no += 1
        if on_progress:
            on_progress('自动搜索：第 %d 轮（预算 %.0f 秒），连续 %d 轮未改进'
                        % (round_no, round_budget, stagnant))
        try:
            result = build(trial_scan, width, length, gap, budget_sec=round_budget,
                           single_roll=single_roll)
        except Exception as exc:
            if best is None:
                raise
            if on_error:
                on_error(str(exc))
            break
        if single_roll:
            key = (-result.packed_area_cm2, -result.packed_count, result.total_used_length_cm)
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
        if clock() - started >= max_search_sec:
            if on_progress:
                on_progress('自动结束：达到搜索时间上限，采用已找到的最佳方案')
            break
        if stagnant >= stagnant_rounds and best.overall_utilization >= UTIL_TARGET:
            if on_progress:
                on_progress('自动结束：连续 %d 轮未改进且已达到 95%%，采用最佳方案' % stagnant)
            break
    return replace(best, elapsed_sec=clock() - started)
