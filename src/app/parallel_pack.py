# -*- coding: utf-8 -*-
"""并行比较文件名序、长边序、短边序，部分多页任务另试拼宽组合。

Python 的 GIL 让同一进程内的多线程无法真正并行，故用 spawn 子进程。
每个子进程跑一次 search_until_stopped（自带多轮深挖），主进程用与
anytime.py 相同的 quality key 比较结果，只回传更优的那个。

短边降序对「大量等宽长条 + 窄条填缝」的批次更敏感：同一批次实测可达
88.87%，而文件名序 / 长边序只能到 88.4% 左右，故加入该起点。

实际耗时受可用 CPU 和各图序停止轮数影响。
"""
from __future__ import annotations

import threading
import math
import time
import traceback
from multiprocessing.connection import wait
from dataclasses import replace

from .anytime import search_until_stopped

# 并行搜索使用的图序；文件名为原始顺序，其余为确定性排序。
ORDERS = ('文件名序', '长边降序', '短边降序')


def _preview_is_valid(scan, result, width, length, gap):
    """只向界面展示完整且经过独立几何检查的中间方案。"""
    expected = {i.index: i for i in scan.items if not i.excluded}
    seen = set()
    if result.unplaced or not result.rolls:
        return False
    for roll in result.rolls:
        for n, p in enumerate(roll.placements):
            item = expected.get(p.item.index)
            if item is None or p.item.index in seen:
                return False
            seen.add(p.item.index)
            if not all(math.isfinite(v) for v in (p.x_cm, p.y_cm, p.w_cm, p.h_cm)):
                return False
            if p.x_cm < -1e-6 or p.y_cm < -1e-6 or p.right_cm > width + 1e-6 or p.bottom_cm > length + 1e-6:
                return False
            if any(abs(a - b) > 0.011 for a, b in zip(sorted((p.w_cm, p.h_cm)), sorted((item.actual_w_cm, item.actual_h_cm)))):
                return False
            for q in roll.placements[n + 1:]:
                if not (p.right_cm + gap <= q.x_cm + 1e-6 or q.right_cm + gap <= p.x_cm + 1e-6 or p.bottom_cm + gap <= q.y_cm + 1e-6 or q.bottom_cm + gap <= p.y_cm + 1e-6):
                    return False
    return seen == set(expected)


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


def _make_build_fn(page_mode: bool, cpsat_cutting: bool, preparation=None):
    """复刻 LayoutWorker.run 中 build_fn 的选择逻辑（只读复用，不改原处）。"""
    from .packer import build_layout
    from .pages import build_fixed_pages

    if page_mode:
        dynamic_cache = {}

        def build_fn(scan, width, length, gap, **kwargs):
            return build_fixed_pages(scan, width, length, gap, cpsat_cutting=cpsat_cutting,
                                     dynamic_cache=dynamic_cache, preparation=preparation, **kwargs)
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


def _needs_extra_rounds(saved):
    # High-utilization repeats usually finish before consuming the extra rounds.
    return saved is not None and len(saved.rolls) == 1 and saved.overall_utilization < 0.97


def _prepare_rounds(channel, scan, order, width, length, gap, stop, extended=False):
    """Only prepare independent shuffles. The main worker still decides when to stop."""
    from .anytime import _round_scan
    ordered = _ordered_scan(scan, order)
    budgets = _page_budgets(ordered, width, length, True)
    build = _make_build_fn(True, True)
    count = 3 if budgets[1] == 20 else (4 if extended else 2)
    for index in range(1, count + 1):
        if stop.is_set():
            break
        try:
            result = build(_round_scan(ordered, index), width, length, gap,
                           budget_sec=budgets[1], single_roll=False, strict_budget=True)
            channel.put((index, budgets[1], result))
        except Exception:
            break  # A missing result is computed normally in the main worker.


def _ready_round(channel, index, budget, scan, width, length, gap):
    from queue import Empty
    try:
        while True:
            number, seconds, result = channel.get_nowait()
            if number < index:
                continue
            if number == index and seconds == budget and result is not None and _preview_is_valid(
                    scan, result, width, length, gap):
                return result
            return None
    except (Empty, EOFError, OSError, ValueError):
        return None


# A second application window must not double the extra strip work.
_strip_slot = threading.Lock()
_extra_round_slot = threading.Lock()


def _strip_variants(scan):
    seen = {tuple(i.index for i in scan.items if not i.excluded)}
    for variant in ('短边降序', '长边降序'):
        alternate = _ordered_scan(scan, variant)
        ids = tuple(i.index for i in alternate.items if not i.excluded)
        if ids not in seen:
            seen.add(ids)
            yield variant, alternate


def _prepare_strips(channel, scan, width, length, gap, stop):
    from .continuous import long_roll
    for name, alternate in _strip_variants(scan):
        if stop.is_set():
            break
        channel.put((name, long_roll(alternate, width, length, gap, stop)))


def _prepared_strip(channel, name, scan, width, length, gap):
    from queue import Empty
    if channel is None:
        return None
    try:
        while True:
            variant, candidate = channel.get_nowait()
            if variant != name:
                continue  # A previous variant may have finished after its fallback.
            if candidate is not None and _preview_is_valid(scan, candidate, width, length, gap):
                return candidate
            return None
    except (Empty, EOFError, OSError, ValueError):
        return None


def _worker(conn, order, scan, width, length, gap, single_roll, page_mode,
            cpsat_cutting, mp_stop, progress_queue, preparation=None, rounds=None,
            search_cap=None):
    """子进程入口：跑一种图序的完整搜索，把结果 pickle 回主进程。"""
    try:
        if order == '连续长卷':
            from .continuous import long_roll
            result = long_roll(scan, width, length, gap, mp_stop)
            if result is not None and single_roll:
                if len(result.rolls) != 1:
                    result = None
                else:
                    result = replace(result, single_roll=True, page_mode=False)
            if result is not None and _preview_is_valid(scan, result, width, length, gap):
                if page_mode and len(result.rolls) > 1:
                    from .continuous import continue_roll
                    conn.send(('best', order, result))
                    for trial in continue_roll(result, mp_stop):
                        if _preview_is_valid(scan, trial, width, length, gap):
                            result = trial
                            conn.send(('best', order, result))
                if page_mode and (len(result.rolls) > 1 or
                                  61 <= len(result.rolls[0].placements) <= 180):
                    from .pages import _material_cost_cm
                    if len(result.rolls) == 1:
                        conn.send(('best', order, result))
                    runner = None
                    for variant, alternate in _strip_variants(scan):
                        if mp_stop.is_set():
                            break
                        trial = _prepared_strip(preparation, variant, alternate, width, length, gap)
                        if trial is None:
                            trial = long_roll(alternate, width, length, gap, mp_stop)
                        if (trial is None or len(trial.rolls) > len(result.rolls)
                                or not _preview_is_valid(scan, trial, width, length, gap)):
                            continue
                        trial = replace(trial, items=scan.items,
                                        warnings=[*trial.warnings, f'连续长卷采用{variant}'])
                        cost = _material_cost_cm(trial.rolls, length)
                        if runner is None or cost < _material_cost_cm(runner.rolls, length):
                            runner = trial
                        if cost < _material_cost_cm(result.rolls, length):
                            result = trial
                            conn.send(('best', order, result))
                    if runner is not None and len(runner.rolls) > 1:
                        for trial in continue_roll(runner, mp_stop, rounds=2):
                            if (_material_cost_cm(trial.rolls, length) <
                                    _material_cost_cm(result.rolls, length)
                                    and _preview_is_valid(scan, trial, width, length, gap)):
                                result = trial
                                conn.send(('best', order, result))
                conn.send(('ok', order, result))
            else:
                conn.send(('err', order, '无有效长卷候选'))
            return
        if order == '拼宽组合':
            from .strip_search import width_order
            from .models import cm_to_units
            g = cm_to_units(gap)
            pieces = [(i, cm_to_units(i.actual_w_cm)+g, cm_to_units(i.actual_h_cm)+g,
                       0, False) for i in scan.items if not i.excluded]
            ordered = width_order(pieces, cm_to_units(width)+g)
            trial_scan = replace(scan, items=ordered+[i for i in scan.items if i.excluded])
        else:
            trial_scan = _ordered_scan(scan, order)
        if order == ORDERS[0] and not mp_stop.is_set():
            try:
                quick_build = _make_build_fn(page_mode, False)
                quick = quick_build(trial_scan, width, length, gap, budget_sec=3.0,
                                    single_roll=False if page_mode else single_roll,
                                    strict_budget=True)
                if _preview_is_valid(scan, quick, width, length, gap):
                    conn.send(('best', order, quick))
            except Exception:
                pass  # 快速方案失败时仍继续正常搜索
        build_fn = _make_build_fn(page_mode, cpsat_cutting, preparation)
        budgets = _page_budgets(scan, width, length, cpsat_cutting) if page_mode else (130.0, 15.0)
        errors = []
        result = search_until_stopped(
            trial_scan, width, length, gap,
            False if page_mode else single_roll, mp_stop,
            build=build_fn,
            on_progress=lambda s: progress_queue.put((order, s)),
            on_best=lambda result: conn.send(('best', order, result)),
            on_error=errors.append, budgets=budgets,
            max_search_sec=search_cap if search_cap else 600,
            prepared=(lambda i, b: _ready_round(rounds, i, b, scan, width, length, gap))
            if rounds is not None else None)
        if errors:
            result.warnings.append('后续搜索失败，已保留之前的最佳方案：' + errors[0])
        conn.send(('ok', order, result))
    except Exception:  # noqa: BLE001
        conn.send(('err', order, traceback.format_exc()))
    finally:
        conn.close()


def search_orders(scan, page_mode, single_roll, seconds=600, use_long_roll=True):
    """Keep the original orders, including for batches that fit one page."""
    count = sum(not item.excluded for item in getattr(scan, 'items', ()))
    if use_long_roll and (page_mode or single_roll) and seconds >= 50 and count >= 2:
        return ORDERS + ('连续长卷',)
    return ORDERS


def run_parallel_best(ctx, scan, width, length, gap, single_roll, page_mode,
                      cpsat_cutting, stop_event, progress_queue, max_search_sec=600,
                      on_best=None, *, try_width_order=False, use_long_roll=True,
                      finalists=None, early=None):
    """spawn 多个进程并行比较图序，返回较优的 LayoutResult。

    ctx 必须是 multiprocessing.get_context('spawn')，由调用方创建以便
    与进度队列 / 停止事件同源。stop_event 是主线程的 threading.Event，
    用守护线程同步到跨进程的 mp_stop。
    """
    deadline = time.monotonic() + max_search_sec
    mp_stop = ctx.Event()
    parents, procs = [], []
    orders = search_orders(scan, page_mode, single_roll, max_search_sec, use_long_roll)
    if try_width_order and page_mode and 20 <= len(getattr(scan, 'items', ())) <= 180:
        orders += ('拼宽组合',)
    # One helper supplies identical fixed-seed candidates to all ordinary workers.
    import os
    from .pages import _prepare_dynamic, ENABLE_DETERMINISTIC
    channels = {}
    helper = None
    items = [i for i in getattr(scan, 'items', ()) if not i.excluded]
    if (page_mode and not single_roll and not ENABLE_DETERMINISTIC
            and (os.cpu_count() or 1) >= 16 and max_search_sec >= 120
            and 20 <= len(items) <= 120 and len({i.index for i in items}) == len(items)
            and sum(i.area_cm2 for i in items) > width * length
            and all(i.fits_sheet(width, length) for i in items)):
        try:
            channels = {o: ctx.Queue(1) for o in orders if o != '连续长卷'}
            worker = ctx.Process(target=_prepare_dynamic,
                                 args=(list(channels.values()), items, width, length, gap))
            worker.start()
            helper = worker
        except (AttributeError, OSError, RuntimeError, TypeError):
            for channel in channels.values():
                channel.close()
            channels = {}
    # Wait until the initial CPU-intensive phase has finished before starting
    # speculative work. Keep these processes under the parent's cancellation scope.
    extended = False
    round_channels = {}
    helpers = []
    if (page_mode and not single_roll and cpsat_cutting and not ENABLE_DETERMINISTIC
            and (os.cpu_count() or 1) >= 16 and max_search_sec >= 260
            and 20 <= len(items) <= 120 and hasattr(ctx, 'Queue')):
        try:
            for order in ORDERS:
                if order in orders:
                    round_channels[order] = ctx.Queue(4)
        except (OSError, RuntimeError, TypeError):
            for channel in round_channels.values():
                channel.close()
            round_channels.clear()
    strip_worker = None
    strip_at = time.monotonic() + 20
    if channels and '连续长卷' in orders and max_search_sec >= 260:
        try:
            channels['连续长卷'] = ctx.Queue(2)
        except (OSError, RuntimeError, TypeError):
            pass
    # Four short rounds can take ~90 s. Start in time for the first deep
    # result, but stagger extra work across windows.
    saved = getattr(early, 'saved', None)
    short_rounds = (bool(round_channels) and _needs_extra_rounds(saved)
                    and _page_budgets(scan, width, length, True)[1] == 15)
    launch_at = time.monotonic() + (75 if short_rounds else 120)
    # Three 45 s starts and six 20 s passes can still improve the multi-page cut.
    # Preserve that opportunity when prefetch shortens the ordinary searches.
    strip_until = time.monotonic() + 260
    for order in orders:
        parent, child = ctx.Pipe(duplex=False)
        args = (child, order, scan, width, length, gap, single_roll,
                page_mode, cpsat_cutting, mp_stop, progress_queue)
        if order in channels or order in round_channels:
            args += (channels.get(order), round_channels.get(order))
        else:
            args += (None, None)
        args += (max_search_sec,)
        p = ctx.Process(target=_worker, args=args)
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

    results, errors, valid_results = {}, [], {}
    preview_key = None
    preview = None
    active = dict(zip(parents, procs))
    strip_pipe = parents[orders.index('连续长卷')] if '连续长卷' in orders else None
    timed_out = False
    try:
        while active:
            # Retain the usual stop rule outside accelerated multi-page runs.
            if (len(active) == 1 and strip_pipe in active and '连续长卷' in results
                    and not (helpers and len(results['连续长卷'].rolls) > 1
                             and time.monotonic() < strip_until)):
                break
            if stop_event.is_set() and results:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if ('连续长卷' in channels and strip_pipe in active and time.monotonic() >= strip_at):
                strip_at = float('inf')
                if _strip_slot.acquire(blocking=False):
                    try:
                        proc = ctx.Process(target=_prepare_strips,
                                           args=(channels['连续长卷'], scan, width, length, gap, mp_stop))
                        proc.start()
                        strip_worker = proc
                    except (OSError, RuntimeError, TypeError, AssertionError):
                        _strip_slot.release()
            if round_channels and time.monotonic() >= launch_at:
                launch_at = float('inf')
                # Let at most one window precompute the third and fourth short
                # rounds. No new processes, and the normal stopping rule still applies.
                if short_rounds:
                    extended = _extra_round_slot.acquire(blocking=False)
                    short_rounds = False
                    if not extended:
                        launch_at = time.monotonic() + 45
                        continue
                for order, channel in round_channels.items():
                    if parents[orders.index(order)] not in active:
                        continue
                    try:
                        proc = ctx.Process(target=_prepare_rounds,
                                           args=(channel, scan, order, width, length, gap, mp_stop, extended))
                        proc.start()
                        helpers.append(proc)
                    except (OSError, RuntimeError, TypeError):
                        continue
            if early is not None and preview is not None:
                seed = early.preferred(preview)
                if len(seed.rolls) > 1 and finalists is not None:
                    ranked = sorted(valid_results.items(), key=lambda pair: quality_key(pair[1], False))
                    early.offer_pool(scan, seed, ranked[1:])
                else:
                    early.offer(seed)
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
                    candidate = status[2]
                    old = results.get(status[1])
                    if old is None or quality_key(candidate, False if page_mode else single_roll) < quality_key(old, False if page_mode else single_roll):
                        results[status[1]] = candidate
                    if on_best is not None and _preview_is_valid(scan, candidate, width, length, gap):
                        key = quality_key(candidate, False if page_mode else single_roll)
                        previous_valid = valid_results.get(status[1])
                        if previous_valid is None or key < quality_key(previous_valid, False if page_mode else single_roll):
                            valid_results[status[1]] = candidate
                        if preview_key is None or key < preview_key:
                            preview_key = key
                            preview = candidate
                            on_best(candidate)
                else:
                    errors.append(status[1] + ': ' + status[2])
                if status[0] != 'best':
                    del active[parent]
                    parent.close()
    finally:
        mp_stop.set()
        if extended:
            _extra_round_slot.release()
        if strip_worker is not None:
            try:
                if strip_worker.is_alive():
                    strip_worker.terminate()
                strip_worker.join(.5)
            finally:
                _strip_slot.release()
        for p in procs + helpers:
            if p.is_alive():
                p.terminate()
        for p in procs + helpers:
            p.join(timeout=0.2)
        for channel in round_channels.values():
            channel.close()
        for parent in active:
            parent.close()
        if helper is not None:
            if helper.is_alive():
                helper.terminate()
            helper.join(.5)
        for channel in channels.values():
            channel.close()
        syncer.join(0.5)

    if not results:
        raise RuntimeError(('搜索达到时间上限且未获得可用结果' if timed_out else '所有图序均失败') + '：' + ' | '.join(errors)[:500])
    pool = valid_results if valid_results else results
    winner = min(pool, key=lambda name: quality_key(pool[name], False if page_mode else single_roll))
    best = pool[winner]
    if finalists is not None and page_mode and len(best.rolls) > 1:
        for name in sorted(pool, key=lambda n: quality_key(pool[n], False)):
            candidate = pool[name]
            if name != winner and _preview_is_valid(scan, candidate, width, length, gap):
                finalists.append((name, candidate))
    if timed_out:
        best.warnings.append('达到搜索时间上限，采用已完成的最佳方案')
    best.warnings.append('已并行比较 %d 种图序（%s），采用%s'
                         % (len(results), ' / '.join(results), winner))
    return best


def polish_large_page(scan, result, stop_event, seconds=35):
    """Rebuild edge groups on a complete page above the whole-roll solver limit."""
    from .strip_search import refine_blocks
    if (not result.page_mode or result.single_roll or result.pattern_source or
            result.unplaced or result.filler_indices or len(result.rolls) != 1 or
            not 61 <= len(result.rolls[0].placements) <= 180 or
            seconds <= 0 or stop_event.is_set()):
        return result
    deadline = time.monotonic() + seconds
    width, length, gap = result.roll_width_cm, result.roll_length_cm, result.gap_cm
    best = result
    for step in range(24):
        if stop_event.is_set() or time.monotonic() >= deadline:
            break
        pages = refine_blocks(best.rolls, width, length, gap, deadline, 1,
                              wide=step % 2 == 0, targeted="edge",
                              stop_event=stop_event, seed_offset=196 + step)
        if len(pages) != 1 or pages[0].used_length_cm >= best.total_used_length_cm:
            continue
        page = replace(pages[0], max_length_cm=pages[0].used_length_cm)
        trial = replace(best, rolls=[page], suggestions=[], polish_passes=best.polish_passes+1)
        if _preview_is_valid(scan, trial, width, length, gap):
            best = trial
    return best


def _edge_polish_worker(sender, result, deadline):
    from .strip_search import polish_page_result
    try:
        candidate = polish_page_result(result, threading.Event(),
                                       max(0, deadline-time.monotonic()), targeted="edge")
        sender.send(candidate)
    finally:
        sender.close()


def _paths_worker(sender, result, deadline):
    from .strip_search import refine_paths
    try:
        from .page_compact import sweep
        now = time.monotonic()
        original = result
        result = sweep(result, now + max(0, deadline-now)*0.2)
        if len(result.rolls) == 1:
            sender.send(result)
            return
        pages = refine_paths(result.rolls, result.roll_width_cm, result.roll_length_cm,
                             result.gap_cm, threading.Event(), deadline)
        if pages is not result.rolls:
            pages[-1] = replace(pages[-1], max_length_cm=pages[-1].used_length_cm)
            sender.send(replace(result, rolls=pages, suggestions=[],
                                polish_passes=result.polish_passes+3))
        elif result is not original:
            sender.send(result)
    finally:
        sender.close()


def _alternate(result, finalists):
    def geometry(r):
        return tuple(sorted((p.x_cm, p.y_cm, p.w_cm, p.h_cm)
                            for p in page.placements) for page in r.rolls)
    current = geometry(result)
    for name, other in finalists:
        if (other.page_mode and not other.single_roll and not other.pattern_source
                and not other.unplaced and not other.filler_indices
                and len(other.rolls) == len(result.rolls)
                and (other.roll_width_cm, other.roll_length_cm, other.gap_cm)
                == (result.roll_width_cm, result.roll_length_cm, result.gap_cm)
                and all(len(page.placements) <= 180 for page in other.rolls[-2:])
                and geometry(other) != current):
            return replace(other, warnings=[*other.warnings, f'联合精排采用备选图序（{name}）'])
    return None


def polish_competing(scan, result, stop_event, seconds=35, *, finalists=()):
    """Compare gap, edge and cross-page searches within one time window."""
    import multiprocessing
    from .pages import _material_cost_cm
    from .strip_search import polish_page_result

    if stop_event.is_set() or seconds <= 0:
        return result
    if (not result.page_mode or result.single_roll or result.pattern_source or
            result.unplaced or result.filler_indices or len(result.rolls) < 2 or
            any(len(r.placements) > 180 for r in result.rolls[-2:])):
        return polish_page_result(result, stop_event, seconds)

    deadline = time.monotonic() + seconds
    ctx = multiprocessing.get_context("spawn")
    workers = []
    pending = []
    try:
        # Keep the original two searches for page elimination. The extra
        # trajectory only optimizes the cut between two existing pages.
        targets = (_edge_polish_worker, _paths_worker) if len(result.rolls) == 2 else (_edge_polish_worker,)
        jobs = [(target, result) for target in targets]
        alternate = _alternate(result, finalists) if finalists else None
        if alternate is not None:
            jobs.append((_edge_polish_worker, alternate))
        for target, seed in jobs:
            if stop_event.is_set() or time.monotonic() >= deadline:
                break
            receiver, sender = ctx.Pipe(duplex=False)
            worker = ctx.Process(target=target, args=(sender, seed, deadline))
            try:
                worker.start()
            except (OSError, RuntimeError, TypeError, AttributeError):
                receiver.close()
                continue
            finally:
                sender.close()
            workers.append(worker)
            pending.append(receiver)
        best = polish_page_result(result, stop_event, max(0, deadline-time.monotonic()))
        length = result.roll_length_cm
        while pending and not stop_event.is_set():
            ready = wait(pending, timeout=.05)
            for receiver in ready:
                pending.remove(receiver)
                try:
                    candidate = receiver.recv()
                except (EOFError, OSError):
                    continue
                finally:
                    receiver.close()
                if (_material_cost_cm(candidate.rolls, length) <
                        _material_cost_cm(best.rolls, length) - .001 and
                        _preview_is_valid(scan, candidate, result.roll_width_cm,
                                          length, result.gap_cm)):
                    best = candidate
            if time.monotonic() >= deadline + .25:
                break
        return best
    finally:
        for receiver in pending:
            receiver.close()
        for worker in workers:
            worker.join(.1)
            if worker.is_alive():
                worker.terminate()
                worker.join(.5)
