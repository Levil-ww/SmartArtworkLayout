# -*- coding: utf-8 -*-
"""持续试排，在停止前始终保留最佳完整方案。"""
from dataclasses import replace
import random
import time

from .packer import build_layout


def search_until_stopped(scan, width, length, gap, single_roll, stop_event,
                         build=build_layout, on_best=None, on_progress=None,
                         on_error=None):
    started = time.monotonic()
    best = None
    best_key = None
    round_no = 0
    while best is None or not stop_event.is_set():
        items = list(scan.items)
        if round_no:
            random.Random(20261127 + round_no).shuffle(items)
        trial_scan = replace(scan, items=items)
        round_no += 1
        if on_progress:
            on_progress('持续搜索：正在计算第 %d 轮；停止后保留当前最佳方案' % round_no)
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
            best = replace(result, elapsed_sec=time.monotonic() - started)
            if on_best:
                on_best(best)
    return replace(best, elapsed_sec=time.monotonic() - started)
