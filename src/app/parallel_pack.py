# -*- coding: utf-8 -*-
"""进程级并行三挖：文件名序 / 长边降序 / 短边降序各跑一次完整搜索，取较优者。

Python 的 GIL 让同一进程内的多线程无法真正并行，故用 spawn 子进程。
每个子进程跑一次 search_until_stopped（自带多轮深挖），主进程用与
anytime.py 相同的 quality key 比较结果，只回传更优的那个。

短边降序对「大量等宽长条 + 窄条填缝」的批次更敏感：同一批次实测可达
88.87%，而文件名序 / 长边序只能到 88.4% 左右，故加入该起点。

墙钟时间 ≈ 单次排版（三个子进程并行）。
"""
from __future__ import annotations

import threading
import time
import traceback
from multiprocessing.connection import wait
from dataclasses import replace

from .anytime import search_until_stopped

# 并行搜索使用的图序；文件名为原始顺序，其余为确定性排序。
ORDERS = ('文件名序', '长边降序', '短边降序')


def _ordered_scan(scan, order: str):
    """按指定图序返回一个副本；文件名序保持原样。"""
    if order == '长边降序':
        return replace(scan, items=sorted(scan.items, key=lambda i: -i.long_cm))
    if order == '短边降序':
        return replace(scan, items=sorted(scan.items, key=lambda i: -i.short_cm))
    return scan


def quality_key(result, single_roll: bool):
    """与 anytime.py 内部完全一致的比较口径，不另造标准。"""
    if single_roll:
        return (-result.packed_count, -result.packed_area_cm2,
                result.total_used_length_cm)
    if getattr(result, 'page_mode', False):
        from .pages import _page_material_cm, _page_quality_key
        area_key = -result.packed_area_cm2 if result.unplaced else 0.0
        return (len(result.unplaced), area_key, len(result.rolls),
                _page_material_cm(result.rolls), *_page_quality_key(result.rolls))
    return (len(result.unplaced), -result.packed_area_cm2,
            result.total_used_length_cm, len(result.rolls))


def _make_build_fn(page_mode: bool, cpsat_cutting: bool):
    """复刻 LayoutWorker.run 中 build_fn 的选择逻辑（只读复用，不改原处）。"""
    from .packer import build_layout
    from .pages import build_fixed_pages

    if page_mode:
        if cpsat_cutting:
            def build_fn(scan, width, length, gap, **kwargs):
                return build_fixed_pages(scan, width, length, gap,
                                         cpsat_cutting=True, **kwargs)
        else:
            build_fn = build_fixed_pages
    elif cpsat_cutting:
        def build_fn(scan, width, length, gap, **kwargs):
            return build_layout(scan, width, length, gap,
                                cpsat_cutting=True, **kwargs)
    else:
        build_fn = build_layout
    return build_fn


def _page_budgets(scan, width: float, length: float, cpsat_cutting: bool):
    """复刻 LayoutWorker.run 中多页模式的预算分配。"""
    area = sum(i.area_cm2 for i in scan.items if not i.excluded)
    need_h = area / max(1e-9, width) / 0.95
    if need_h <= length:
        return (130.0, 15.0)
    if cpsat_cutting:
        return (120.0, 20.0)
    return (45.0, 80.0, 15.0)


def _worker(conn, order, scan, width, length, gap, single_roll, page_mode,
            cpsat_cutting, mp_stop, progress_queue):
    """子进程入口：跑一种图序的完整搜索，把结果 pickle 回主进程。"""
    try:
        trial_scan = _ordered_scan(scan, order)
        build_fn = _make_build_fn(page_mode, cpsat_cutting)
        budgets = _page_budgets(scan, width, length, cpsat_cutting) if page_mode else (130.0, 15.0)
        errors = []
        result = search_until_stopped(
            trial_scan, width, length, gap,
            False if page_mode else single_roll, mp_stop,
            build=build_fn,
            on_progress=lambda s: progress_queue.put((order, s)),
            on_best=lambda result: conn.send(('best', order, result)),
            on_error=errors.append, budgets=budgets)
        if errors:
            result.warnings.append('后续搜索失败，已保留之前的最佳方案：' + errors[0])
        conn.send(('ok', order, result))
    except Exception:  # noqa: BLE001
        conn.send(('err', order, traceback.format_exc()))
    finally:
        conn.close()


def run_parallel_best(ctx, scan, width, length, gap, single_roll, page_mode,
                      cpsat_cutting, stop_event, progress_queue, max_search_sec=600):
    """spawn 三个进程并行跑三种图序，返回较优的 LayoutResult。

    ctx 必须是 multiprocessing.get_context('spawn')，由调用方创建以便
    与进度队列 / 停止事件同源。stop_event 是主线程的 threading.Event，
    用守护线程同步到跨进程的 mp_stop。
    """
    deadline = time.monotonic() + max_search_sec
    mp_stop = ctx.Event()
    parents, procs = [], []
    for order in ORDERS:
        parent, child = ctx.Pipe(duplex=False)
        p = ctx.Process(
            target=_worker,
            args=(child, order, scan, width, length, gap, single_roll,
                  page_mode, cpsat_cutting, mp_stop, progress_queue))
        p.start()
        child.close()
        parents.append(parent)
        procs.append(p)

    def sync_stop():
        while not mp_stop.is_set():
            if stop_event.wait(0.2):
                mp_stop.set()
                break

    syncer = threading.Thread(target=sync_stop, daemon=True)
    syncer.start()

    results, errors = {}, []
    active = dict(zip(parents, procs))
    timed_out = False
    try:
        while active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            for parent in wait(list(active), timeout=min(0.2, remaining)):
                proc = active[parent]
                try:
                    status = parent.recv()
                except (EOFError, OSError):
                    errors.append('%s 子进程异常退出' % proc.pid)
                    del active[parent]
                    parent.close()
                    continue
                if status[0] in ('best', 'ok'):
                    results[status[1]] = status[2]
                else:
                    errors.append(status[1] + ': ' + status[2])
                if status[0] != 'best':
                    del active[parent]
                    parent.close()
    finally:
        mp_stop.set()
        for p in procs:
            if p.is_alive():
                p.terminate()
        for p in procs:
            p.join(timeout=0.2)
        for parent in active:
            parent.close()
        syncer.join(0.5)

    if not results:
        raise RuntimeError(('搜索达到时间上限且未获得可用结果' if timed_out else '所有图序均失败') + '：' + ' | '.join(errors)[:500])
    best = min(results.values(), key=lambda r: quality_key(r, False if page_mode else single_roll))
    if timed_out:
        best.warnings.append('达到搜索时间上限，采用已完成的最佳方案')
    best.warnings.append('已并行比较 %d 种图序（%s），采用较优方案'
                         % (len(results), ' / '.join(results)))
    return best
