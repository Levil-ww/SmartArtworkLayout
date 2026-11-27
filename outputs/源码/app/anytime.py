# -*- coding: utf-8 -*-
"""自动多轮试排，停滞或超时后保留最佳完整方案。"""
from dataclasses import replace
import random
import time

from .packer import build_layout


def search_until_stopped(scan, width, length, gap, single_roll, stop_event,
                         build=build_layout, on_best=None, on_progress=None,
                         on_error=None, stagnant_rounds=4, max_search_sec=120,
                         clock=time.monotonic):
    started = clock()
    best = None
    best_key = None
    round_no = 0
    stagnant = 0
    while best is None or not stop_event.is_set():
        items = list(scan.items)
        if round_no:
            random.Random(20261127 + round_no).shuffle(items)
        trial_scan = replace(scan, items=items)
        round_no += 1
        if on_progress:
            on_progress('自动搜索：正在计算第 %d 轮，连续 %d 轮未改进' % (round_no, stagnant))
        try:
            result = build(trial_scan, width, length, gap, budget_sec=3.0,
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
        if stagnant >= stagnant_rounds or clock() - started >= max_search_sec:
            if on_progress:
                reason = '连续 %d 轮未改进' % stagnant if stagnant >= stagnant_rounds else '达到搜索时间上限'
                on_progress('自动结束：%s，采用已找到的最佳方案' % reason)
            break
    return replace(best, elapsed_sec=clock() - started)
