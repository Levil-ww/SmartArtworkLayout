# -*- coding: utf-8 -*-
"""自动多轮试排，停滞或超时后保留最佳完整方案。"""
from dataclasses import replace
import random
import time

from .models import UTIL_TARGET
from .packer import build_layout


def search_until_stopped(scan, width, length, gap, single_roll, stop_event,
                         build=build_layout, on_best=None, on_progress=None,
                         on_error=None, stagnant_rounds=4, max_search_sec=300,
                         clock=time.monotonic,
                         budgets=(130.0, 15.0), max_rounds=2):
    """自动多轮试排：首轮用大预算把原始顺序排深，再用 1 轮小预算扰动，
    取最佳完整方案。

    首轮 130s：让卷内多起点重启 / LNS / CP-SAT 有足够时间发现并压缩出好结构。多起点重启是确定性的（每个 seed 跑完整），但
    一轮内能跑完多少个重启取决于 CPU 速度，首轮越深、越可能跑完发现好结构所
    需的重启数——实测首轮预算低于 ~125s 时，32 张这类批次会稳定卡在更松的
    布局（~907cm / 94.3%），≥130s 才常能压到 ~895cm（95.6%）。剩余给
    1 轮短扰动（打乱图序），跨轮保留最优；短扰动只接受更短用布，不会退化。
    对 >60 张（CP-SAT 被跳过）的批次，单轮深挖也比拆成多轮浅搜更不劣（实测
    多轮浅搜会让大批次利用率回退），故统一用深首轮。

    首轮行为完全不变；从第 2 轮起给 build 传 strict_budget=True，让各阶段
    严格收口在本轮 deadline 内。原先 15/20 秒的扰动轮会因独立预算池实际跑到
    85~110 秒（实测 66 张 300s 上限反而耗时 352.7s 且结果与 150s 上限一致），
    这些超支不产生更优结果，故只保留 1 轮并按预算硬收口。

    max_rounds 限制总轮数（默认 2：深首轮 + 1 轮扰动）；每轮取剩余时间的
    0.9 封顶，留 10% 余量防止 build 阶段越过 deadline。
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
        items = list(scan.items)
        if round_no:
            random.Random(20261127 + round_no).shuffle(items)
        trial_scan = replace(scan, items=items)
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
        if stagnant >= stagnant_rounds and best.overall_utilization >= UTIL_TARGET:
            if on_progress:
                on_progress('自动结束：连续 %d 轮未改进且已达到 95%%，采用最佳方案' % stagnant)
            break
    return replace(best, elapsed_sec=clock() - started)
