# -*- coding: utf-8 -*-
"""PyQt5 界面：批次选择、排版、预览、报表、导出与多窗口。"""
from __future__ import annotations

import multiprocessing as mp
import hashlib
import json
import queue
import re
import threading
from time import monotonic
import traceback
from collections import Counter, OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageOps
# Direct UI imports must follow the same native library order as main.py.
try:
    from ortools.sat.python import cp_model as _preload_cp_model
except ImportError:
    _preload_cp_model = None

from PyQt5.QtCore import (QPoint, QRect, QRectF, QSize, Qt, QThread, QTimer,
                          QUrl, QSettings, pyqtSignal)
from PyQt5.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QImageReader,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QToolTip,
    QTreeView,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)

from . import __version__
from .exporter import (ExportCancelled, export_layout, export_layout_bands,
                       export_roll_bands, image_to_srgb)


def _diag_log(msg: str) -> None:
    """崩溃诊断日志（与 main._run_log 写同一文件），定位闪退前执行到哪一步。"""
    try:
        import os
        import datetime
        with open(os.path.join(os.environ.get("TEMP", str(Path.home())),
                               "AutoLayoutTool_run.log"), "a", encoding="utf-8") as f:
            f.write("[%s] %s\n"
                    % (datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3], msg))
    except Exception:  # noqa: BLE001
        pass


def _platform_is_windows() -> bool:
    """非 windows 平台（offscreen/minimal 等）下，QMessageBox 的模态 exec_() 会触发
    native 访问冲突（0xC0000005）导致进程闪退。此时返回 False 以跳过模态弹框。
    windows 平台始终返回 True，行为不变。"""
    try:
        from PyQt5.QtWidgets import QApplication
        return QApplication.platformName() == "windows"
    except Exception:  # noqa: BLE001
        return True
from .models import UTIL_TARGET, ExportResult, ImageItem, LayoutResult, ScanResult
from .packer import add_fillers, build_layout, plan_fillers, polish_single_roll, remove_fillers
from .anytime import search_until_stopped
from .early_polish import EarlyPolish, HistoryPolish
from .parallel_pack import search_orders, run_parallel_best
from .layout_history import fingerprint, choose_and_save, load_complete, _quality
from .reference_import import generate_template
from .report import build_report_html
from .naming import BLEED_TOTAL_CM, natural_key, export_batch_name, validate_item
from .scanner import SUPPORTED_EXTS, apply_exclusion, scan_files, scan_folder

_WINDOWS: List["MainWindow"] = []

PALETTE = [
    "#8ab6e8", "#f5b26b", "#8fd694", "#ef8ba3", "#9b9ff0", "#f3d06a",
    "#78cfc3", "#dd8f8f", "#a9c979", "#c39ce0", "#eca8c6", "#9ec7dd",
]


def _fmt_elapsed(seconds: float) -> str:
    minutes, tenths = divmod(round(seconds * 10), 600)
    prefix = f"{minutes}分" if minutes else ""
    return f"总耗时 {prefix}{tenths / 10:.1f}秒"


def _fmt_util(v: float) -> str:
    return "%.1f%%" % (v * 100)


class ToolbarLayout(QLayout):
    """预览工具条布局：左段按钮左对齐、右段按钮右对齐。

    宽度足够时左右两段排在同一行（右段贴右边）；宽度不足时右段整体
    折到下一行并保持右对齐，按钮文字始终按完整宽度显示。
    """

    def __init__(self, parent=None, h_spacing=6, v_spacing=6):
        super().__init__(parent)
        self._left = []
        self._right = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

    def addItem(self, item):
        self._left.append(item)

    def add_right(self, widget):
        """加入右对齐分组（按加入顺序从左到右排列）。"""
        self.addChildWidget(widget)
        self._right.append(QWidgetItem(widget))

    def count(self):
        return len(self._left) + len(self._right)

    def itemAt(self, index):
        if 0 <= index < len(self._left):
            return self._left[index]
        index -= len(self._left)
        if 0 <= index < len(self._right):
            return self._right[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._left):
            return self._left.pop(index)
        index -= len(self._left)
        if 0 <= index < len(self._right):
            return self._right.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        margins = self.contentsMargins()
        items = self._left + self._right
        spacing = self._h_spacing * max(0, len(items) - 1)
        width = sum(item.sizeHint().width() for item in items) + spacing
        height = max((item.sizeHint().height() for item in items), default=0)
        return QSize(width + margins.left() + margins.right(),
                     height + margins.top() + margins.bottom())

    def minimumSize(self):
        size = QSize()
        for item in self._left + self._right:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(),
                            margins.top() + margins.bottom())

    def _wrap_lines(self, items, width):
        """按可用宽度把一组按钮拆成若干行，返回 [(按钮列表, 行宽), ...]。"""
        lines = []
        current, current_w = [], 0
        for item in items:
            w = item.sizeHint().width()
            if current and current_w + self._h_spacing + w > width:
                lines.append((current, current_w))
                current, current_w = [], 0
            current_w += (self._h_spacing if current else 0) + w
            current.append(item)
        if current:
            lines.append((current, current_w))
        return lines

    def _do_layout(self, rect, test_only):
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(),
                             -margins.right(), -margins.bottom())
        width = max(0, area.width())
        left_lines = self._wrap_lines(self._left, width)
        right_lines = self._wrap_lines(self._right, width)

        # 左右两段都能各自排成一行且并排放得下时，右段贴右边
        single_row = (
            len(left_lines) <= 1 and len(right_lines) <= 1
            and (not left_lines or not right_lines
                 or left_lines[0][1] + self._h_spacing + right_lines[0][1] <= width))

        rows = []
        if single_row:
            segments = []
            if left_lines:
                segments.append((area.x(), left_lines[0][0]))
            if right_lines:
                segments.append((area.x() + width - right_lines[0][1], right_lines[0][0]))
            if segments:
                rows.append(segments)
        else:
            for items, line_w in left_lines:
                rows.append([(area.x(), items)])
            for items, line_w in right_lines:
                rows.append([(max(area.x(), area.x() + width - line_w), items)])

        y = area.y()
        for segments in rows:
            row_height = 0
            for x, items in segments:
                cursor = x
                for item in items:
                    hint = item.sizeHint()
                    if not test_only:
                        item.setGeometry(QRect(QPoint(cursor, y), hint))
                    cursor += hint.width() + self._h_spacing
                    row_height = max(row_height, hint.height())
            y += row_height + self._v_spacing
        if rows:
            y -= self._v_spacing
        return y - rect.y() + margins.bottom()


def _cluster_bands(hits):
    """把图稿按纵向连续性合并成横带 [(起 cm, 止 cm), ...]。"""
    hits = sorted(hits, key=lambda p: (p.y_cm, p.x_cm))
    bands: List[List[float]] = []
    for p in hits:
        if bands and p.y_cm <= bands[-1][1] + 1e-6:
            bands[-1][1] = max(bands[-1][1], p.bottom_cm)
        else:
            bands.append([p.y_cm, p.bottom_cm])
    return [(a, b) for a, b in bands]


def _parse_width_cm(text: str) -> float:
    """解析卷宽输入（单位 mm），兼容用户输入「1625.0mm」「1625 mm」等形式。"""
    m = re.search(r"[-+]?\d*\.?\d+", text or "")
    if not m:
        raise ValueError("卷宽输入无效：%r" % text)
    return float(m.group()) / 10.0


def _can_upload_fillers(layout: Optional[LayoutResult]) -> bool:
    """当前排版是否还能补图。

    利用率达到 95% 后，只要卷内仍有 ≥5cm 的可补空档，就允许继续补图；
    利用率低于 95% 时保持原有行为。
    """
    if layout is None or not layout.rolls:
        return False
    return layout.overall_utilization < UTIL_TARGET or layout.max_fillable_hole_cm >= 5.0


from .pages import build_fixed_pages

# 自动搜索收尾抛光的预算（秒）。实测整卷 CP-SAT 从最终布局出发约 60 秒收敛，
# 再延长没有收益；只在自动搜索且结果为单页时启用。
_POLISH_BUDGET_SEC = 60.0
# 收尾局部压实的预算（秒）：build_layout 内部整列右移/长条配对只分到 2~4 秒，
# 最终布局上重跑一轮还能再咬合。实测 26121136(37 张/144cm) 可再省 5~8cm
# （截图那版布局 1968.68cm → 1961.46cm）；只接受用布严格变短的结果，不会变差。
_POLISH_CHAIN_BUDGET_SEC = 50.0
# 自动搜索（含并行比选与收尾抛光）的整轮墙钟上限（秒）。用户要求常规批次
# 尽量 4 分钟内出结果：搜索阶段按「总上限 − 收尾预留」封顶，收尾阶段再按
# 剩余时间缩放预算，超时即采用已找到的最优方案。
_AUTO_TOTAL_BUDGET_SEC = 230.0
_AUTO_POLISH_RESERVE_SEC = 62.0


def _polish_final(scan: ScanResult, result: LayoutResult, gap_cm: float, stop_event,
                  emit, history_key: Optional[str], *, finalists=(), early=None,
                  deadline: Optional[float] = None) -> LayoutResult:
    """自动搜索收尾：对最终采用的布局（含历史最优）先局部压实、再做整卷 CP-SAT。

    多轮搜索收敛后往往还剩大段时间，而 build_layout 内部那次 CP-SAT 的起点
    早于空档压实 / LNS / 整组交换，提示不够好；内部局部改良的预算又被摊薄
    （整列右移约 2 秒、长条配对约 4 秒），最终布局上往往一个都撞不到。这里先
    用一段预算重跑局部压实链，再用整卷 CP-SAT 精修，只接受图稿集合不变、合法
    且严格更短的结果；异常或没有变短时原样返回，因此不会让任何批次结果变差。
    多页自动布局按空隙面积重排末两页，以实际导出长度择优。
    deadline 为整轮自动搜索的墙钟上限；剩余时间不足时按比例缩减各阶段预算。
    """
    def left():
        if deadline is None:
            return float('inf')
        return max(0.0, deadline - monotonic())

    if result is None or not result.rolls or stop_event.is_set() or left() <= 3.0:
        return result
    try:
        if len(result.rolls) > 1:
            from .parallel_pack import polish_competing
            if result.pattern_source or not result.page_mode or result.unplaced:
                return result
            emit('正在比较候选布局并优化末两页空隙…')
            polished = (early.take_pages(scan, result, stop_event, finalists, deadline)
                        if early else None)
            if polished is None:
                polished = polish_competing(scan, result, stop_event,
                                            seconds=min(35.0, left()), finalists=finalists)
            if not stop_event.is_set() and not polished.filler_indices and left() > 3.0:
                from .page_compact import refine_auto
                emit('正在压紧图稿，减少页内空白…')
                polished = refine_auto(polished, stop_event, seconds=min(6.0, left()))
            if polished is result or history_key is None:
                return polished
            return choose_and_save(scan, polished, history_key)
        count = len(result.rolls[0].placements)
        if count <= 60:
            polished = (early.take(scan, result, stop_event, deadline)
                        if early is not None else None)
            if stop_event.is_set():
                return result
            if polished is None:
                chain_budget = min(_POLISH_CHAIN_BUDGET_SEC, left() * 0.45)
                cp_budget = min(_POLISH_BUDGET_SEC, max(0.0, left() - chain_budget - 2.0))
                if chain_budget + cp_budget < 8.0:
                    return result
                emit('收尾抛光：局部压实 %.0f 秒 + 整卷 CP-SAT %.0f 秒（只接受更短的方案）…'
                     % (chain_budget, cp_budget))
                polished = polish_single_roll(result, gap_cm, cp_budget, emit,
                                              chain_budget=chain_budget)
        elif (count <= 180 and result.page_mode and not result.single_roll
              and not result.pattern_source and not result.unplaced and not result.filler_indices):
            from .parallel_pack import polish_large_page
            emit('正在重排单页边缘和内部空隙（最多 35 秒）…')
            polished = polish_large_page(scan, result, stop_event, seconds=min(35.0, left()))
        else:
            polished = result
        if polished.total_used_length_cm >= result.total_used_length_cm:
            polished = result
        if (not polished.pattern_source and not polished.unplaced
                and not polished.filler_indices and not stop_event.is_set() and left() > 3.0):
            from .page_compact import refine_auto
            emit('正在拼宽、局部重排并压紧图稿…')
            polished = refine_auto(polished, stop_event, seconds=min(6.0, left()))
        if polished is result:
            return result
        if history_key is not None:
            try:
                polished = choose_and_save(scan, polished, history_key)
            except OSError:
                pass
        return polished
    except Exception:  # noqa: BLE001
        return result


class LayoutWorker(QThread):
    progress = pyqtSignal(str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, scan: ScanResult, width_cm: float, length_cm: float, gap_cm: float,
                 budget_sec: float = 3.0, single_roll: bool = False,
                 continuous: bool = False, page_mode: bool = False,
                 cpsat_cutting: bool = False):
        super().__init__()
        self.scan = scan
        self.width_cm = width_cm
        self.length_cm = length_cm
        self.gap_cm = gap_cm
        self.budget_sec = budget_sec
        self.single_roll = single_roll
        self.continuous = continuous
        self.page_mode = page_mode
        self.cpsat_cutting = cpsat_cutting
        self.stop_event = threading.Event()

    def run(self):
        try:
            try:
                history_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                          self.gap_cm, self.single_roll,
                                          self.page_mode, self.cpsat_cutting)
            except OSError:
                history_key = None
            if self.continuous:
                errors = []
                if self.page_mode:
                    if self.cpsat_cutting:
                        def build_fn(scan, width, length, gap, **kwargs):
                            return build_fixed_pages(scan, width, length, gap,
                                                     cpsat_cutting=True, **kwargs)
                    else:
                        build_fn = build_fixed_pages
                elif self.cpsat_cutting:
                    def build_fn(scan, width, length, gap, **kwargs):
                        return build_layout(scan, width, length, gap,
                                            cpsat_cutting=True, **kwargs)
                else:
                    build_fn = build_layout
                if self.page_mode:
                    # 多页模式按面积估算实际是否需要多页：
                    # 一页能排下时用单页预算（130s），否则首轮给大预算，
                    # 让整体排版切页的全局搜索有足够时间。
                    area = sum(i.area_cm2 for i in self.scan.items if not i.excluded)
                    need_h = area / max(1e-9, self.width_cm) / 0.95
                    if need_h <= self.length_cm:
                        page_budgets = (130.0, 15.0)
                    elif self.cpsat_cutting:
                        page_budgets = (120.0, 20.0)
                    else:
                        page_budgets = (45.0, 80.0, 15.0)
                else:
                    page_budgets = (130.0, 15.0)
                result = search_until_stopped(
                    self.scan, self.width_cm, self.length_cm, self.gap_cm,
                    False if self.page_mode else self.single_roll, self.stop_event,
                    build=build_fn,
                    on_progress=self.progress.emit, on_error=errors.append,
                    budgets=page_budgets)
                if errors:
                    result.warnings.append('后续搜索失败，已保留之前的最佳方案：' + errors[0])
            else:
                if self.page_mode:
                    result = build_fixed_pages(
                        self.scan, self.width_cm, self.length_cm,
                        self.gap_cm, progress=self.progress.emit,
                        budget_sec=self.budget_sec,
                        single_roll=self.single_roll,
                        cpsat_cutting=self.cpsat_cutting)
                else:
                    result = build_layout(
                        self.scan, self.width_cm, self.length_cm,
                        self.gap_cm, progress=self.progress.emit,
                        budget_sec=self.budget_sec,
                        single_roll=self.single_roll,
                        cpsat_cutting=self.cpsat_cutting)
            if history_key is not None:
                try:
                    current_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                              self.gap_cm, self.single_roll,
                                              self.page_mode, self.cpsat_cutting)
                    if current_key == history_key:
                        result = choose_and_save(self.scan, result, history_key)
                    else:
                        history_key = None
                except OSError:
                    history_key = None
            if self.continuous:
                result = _polish_final(self.scan, result, self.gap_cm,
                                       self.stop_event, self.progress.emit, history_key)
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)


class ParallelLayoutWorker(QThread):
    """自动搜索模式下并行跑多种图序，取较优者（墙钟≈单次排版）。"""

    progress = pyqtSignal(str)
    preview = pyqtSignal(object)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, scan: ScanResult, width_cm: float, length_cm: float,
                 gap_cm: float, single_roll: bool = False,
                 page_mode: bool = False, cpsat_cutting: bool = False, *,
                 force_search: bool = False, started_at: Optional[float] = None):
        super().__init__()
        self.force_search = force_search
        self.reused_history = False
        self.scan = scan
        self.width_cm = width_cm
        self.length_cm = length_cm
        self.gap_cm = gap_cm
        self.single_roll = single_roll
        self.page_mode = page_mode
        self.cpsat_cutting = cpsat_cutting
        self.stop_event = threading.Event()
        self._pump_stop = threading.Event()
        self._ctx = mp.get_context('spawn')
        self._progress_q = self._ctx.Queue()
        # 整轮自动搜索的墙钟上限：搜索阶段留出收尾抛光的预留时间。
        self._deadline = (started_at if started_at is not None else monotonic()) \
            + _AUTO_TOTAL_BUDGET_SEC

    def _pump_progress(self):
        while not self._pump_stop.is_set():
            try:
                order, msg = self._progress_q.get(timeout=0.3)
            except queue.Empty:
                continue
            self.progress.emit('并行排版 · %s：%s' % (order, msg))

    def run(self):
        pump = threading.Thread(target=self._pump_progress, daemon=True)
        early = EarlyPolish(self._ctx, self.gap_cm, _POLISH_BUDGET_SEC, _POLISH_CHAIN_BUDGET_SEC,
                            budget_sec=_AUTO_TOTAL_BUDGET_SEC)
        history = HistoryPolish(self._ctx)
        _diag_log("parallel worker run start")
        try:
            try:
                history_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                          self.gap_cm, self.single_roll,
                                          self.page_mode, self.cpsat_cutting)
            except OSError:
                history_key = None

            saved = None
            if history_key and self.page_mode and not self.single_roll:
                saved = load_complete(self.scan, history_key, self.width_cm,
                                      self.length_cm, self.gap_cm)
                if saved is not None:
                    if not self.force_search and saved.overall_utilization >= 0.97:
                        self.reused_history = True
                        _diag_log("verified history reused packed=%d" % saved.packed_count)
                        self.done.emit(saved)
                        return
                    self.preview.emit(saved)
                    early.saved = saved
                    history.start(saved)

            def preview(layout):
                if saved is None or _quality(layout) < _quality(saved):
                    self.preview.emit(layout)

            pump.start()
            orders = search_orders(self.scan, self.page_mode, self.single_roll)
            self.progress.emit('%d 种方案并行排版，取较优方案…' % len(orders))
            finalists = []
            search_sec = max(30.0, self._deadline - monotonic() - _AUTO_POLISH_RESERVE_SEC)
            result = run_parallel_best(
                self._ctx, self.scan, self.width_cm, self.length_cm, self.gap_cm,
                self.single_roll, self.page_mode, self.cpsat_cutting,
                self.stop_event, self._progress_q, max_search_sec=search_sec,
                on_best=preview, finalists=finalists, early=early)
            _diag_log("run_parallel_best returned packed=%d used=%.1f"
                      % (result.packed_count, result.total_used_length_cm))

            if history_key is not None:
                try:
                    current_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                              self.gap_cm, self.single_roll,
                                              self.page_mode, self.cpsat_cutting)
                    if current_key == history_key:
                        result = choose_and_save(self.scan, result, history_key)
                    else:
                        history_key = None
                except OSError:
                    history_key = None
            result = _polish_final(self.scan, result, self.gap_cm,
                                   self.stop_event, self.progress.emit, history_key,
                                   finalists=finalists, early=early,
                                   deadline=self._deadline)
            if saved is not None and history_key and not self.stop_event.is_set():
                candidate = history.compare(self.scan, result)
                if candidate is not result:
                    result = choose_and_save(self.scan, candidate, history_key)
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)
        finally:
            history.close()
            early.close()
            self._pump_stop.set()
            if pump.is_alive():
                pump.join(1.0)


class ReferenceImportWorker(QThread):
    """后台从人工参考排布图生成模板，避免界面卡顿。"""

    progress = pyqtSignal(str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, scan: ScanResult, paths, width_cm: float, page_cm: float,
                 gap_cm: float):
        super().__init__()
        self.scan = scan
        self.paths = [Path(p) for p in paths]
        self.width_cm = width_cm
        self.page_cm = page_cm
        self.gap_cm = gap_cm
        self.stop_event = threading.Event()

    def run(self):
        try:
            result = generate_template(
                self.scan, self.paths, self.width_cm, self.page_cm, self.gap_cm,
                progress=self.progress.emit, stop_event=self.stop_event)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc) or exc.__class__.__name__)
        else:
            self.done.emit(result)


class ExportWorker(QThread):
    progress = pyqtSignal(int, str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, layout: LayoutResult, scan: ScanResult, out_base: Path,
                 compression: str):
        super().__init__()
        self.layout = layout
        self.scan = scan
        self.out_base = out_base
        self.compression = compression
        self.cancel_event = threading.Event()

    def run(self):
        try:
            result = export_layout(
                self.layout, self.out_base,
                compression=self.compression,
                progress=lambda f, m: self.progress.emit(int(f * 100), m),
                cancel=self.cancel_event.is_set,
            )
        except ExportCancelled:
            self.cancelled.emit()
        except (ValueError, OSError) as exc:
            # 源文件缺失、图稿变化等可通过用户操作恢复的问题，直接给出原因
            self.failed.emit(str(exc) or exc.__class__.__name__)
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)


class ExportSliceWorker(QThread):
    """后台导出若干横带合并后的 TIFF（尾料节选/框选组合/剩余图稿），避免界面卡死。"""

    progress = pyqtSignal(int, str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, layout: LayoutResult, segments, out_base: Path,
                 compression: str, selected_indices=None):
        super().__init__()
        self.layout = layout
        # segments: [(卷号, 起点 cm, 终点 cm), ...] 按输出顺序首尾相接
        self.segments = [(int(r), float(a), float(b)) for r, a, b in segments]
        self.out_base = out_base
        self.compression = compression
        self.selected_indices = (set(selected_indices)
                                 if selected_indices is not None else None)
        self.cancel_event = threading.Event()

    def run(self):
        try:
            result = export_layout_bands(
                self.layout, self.segments,
                self.out_base, compression=self.compression,
                progress=lambda f, m: self.progress.emit(int(f * 100), m),
                cancel=self.cancel_event.is_set,
                selected_indices=self.selected_indices,
            )
        except ExportCancelled:
            self.cancelled.emit()
        except (ValueError, OSError) as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)


class LeftoverDialog(QDialog):
    """尾料节选：把整版按整幅切缝拆成组合，勾选任意组合合并成一张 TIFF。

    典型用法：30m 卷排一批用了 24m，还剩 6m；从下一批排版里挑若干组合，
    总长不超过 6m，合并后直接打印到余料上，不必为尾料另开一整卷。尾料
    可以来自本卷，也可以是其他批次剩余下来的布料。
    """

    def __init__(self, layout: LayoutResult, canvas=None, batch_name: str = "",
                 default_dir: Optional[Path] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("尾料节选（按组合裁切打印）")
        self.resize(780, 600)
        self.layout = layout
        self.canvas = canvas
        self.batch_name = batch_name or "排版"
        self.default_dir = Path(default_dir) if default_dir is not None else Path.home()
        self.worker: Optional[ExportSliceWorker] = None
        self._combos = []

        root = QVBoxLayout(self)
        tip = QLabel(
            "整版已按「可整幅横切」的缝隙拆成若干组合。勾选任意组合（可以不连续），"
            "所选组合会按顺序合并成一张 TIFF，用来打印到卷尾或其他批次剩余的尾料上；"
            "未勾选的组合不导出，组合边界不会剪断图稿。剩下的组合可用「导出剩余组合…」"
            "一键合并成另一张连续的 TIFF。")
        tip.setWordWrap(True)
        root.addWidget(tip)

        row = QHBoxLayout()
        row.addWidget(QLabel("卷/页"))
        self.combo_roll = QComboBox()
        for r in layout.rolls:
            if r.placements:
                self.combo_roll.addItem(
                    "第 %d %s" % (r.index, "页" if layout.page_mode else "卷"), r.index)
        self.combo_roll.setFixedWidth(110)
        self.combo_roll.currentIndexChanged.connect(self._rebuild)
        row.addWidget(self.combo_roll)
        row.addSpacing(12)
        row.addWidget(QLabel("可用余料"))
        self.spin_available = QDoubleSpinBox()
        self.spin_available.setRange(0.0, 200000.0)
        self.spin_available.setDecimals(0)
        self.spin_available.setSingleStep(100.0)
        self.spin_available.setSuffix(" mm")
        self.spin_available.setFixedWidth(120)
        self.spin_available.setToolTip("这一卷用完后剩下的布料长度；选中的组合总长不能超过它")
        tail_mm = round(layout.tail_available_cm * 10.0)
        self.spin_available.setValue(float(tail_mm) if tail_mm > 0 else 6000.0)
        self.spin_available.valueChanged.connect(self._update_summary)
        row.addWidget(self.spin_available)
        row.addStretch(1)
        root.addLayout(row)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["组合", "起始(mm)", "结束(mm)", "用布长(mm)", "张数"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for col in range(1, 5):
            head.setSectionResizeMode(col, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._update_summary)
        root.addWidget(self.table, 1)

        self.lbl_summary = QLabel("")
        self.lbl_summary.setWordWrap(True)
        root.addWidget(self.lbl_summary)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        btns.addWidget(self.btn_close)
        self.btn_export_rest = QPushButton("导出剩余组合…")
        self.btn_export_rest.setToolTip(
            "把未勾选的组合按顺序合并成一张连续的 TIFF，用来打印到新的一整卷布上")
        self.btn_export_rest.setEnabled(False)
        self.btn_export_rest.clicked.connect(self._export_rest)
        btns.addWidget(self.btn_export_rest)
        self.btn_export = QPushButton("导出选中组合…")
        self.btn_export.setObjectName("primary")
        self.btn_export.clicked.connect(self._export)
        btns.addWidget(self.btn_export)
        root.addLayout(btns)

        self._rebuild()

    # ---------- 组合列表 ----------
    def _rebuild(self):
        roll_index = self.combo_roll.currentData()
        roll = next((r for r in self.layout.rolls if r.index == roll_index), None)
        self._combos = roll.combinations() if roll is not None else []
        self.table.setRowCount(len(self._combos))
        for row, c in enumerate(self._combos):
            values = [str(c.index), "%.0f" % (c.start_cm * 10.0),
                      "%.0f" % (c.end_cm * 10.0), "%.0f" % c.length_mm, str(c.count)]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, col, item)
        if not self._combos:
            self.lbl_summary.setText("这一卷没有可裁切的组合。")
            self.btn_export.setEnabled(False)
            self.btn_export_rest.setEnabled(False)
            return
        # 默认选中从卷头开始、累计长度不超过可用余料的组合
        avail_mm = self.spin_available.value()
        start_cm = self._combos[0].start_cm
        upto = 0
        for i, c in enumerate(self._combos):
            if (c.end_cm - start_cm) * 10.0 <= avail_mm + 1e-6:
                upto = i
            else:
                break
        for i in range(upto + 1):
            for col in range(5):
                cell = self.table.item(i, col)
                if cell is not None:
                    cell.setSelected(True)
        self._update_summary()

    def _selected_rows(self) -> List[int]:
        model = self.table.selectionModel()
        if model is None:
            return []
        return sorted({idx.row() for idx in model.selectedRows()})

    def _selection(self):
        """返回 (rows, bands)：所选组合行号与对应的横带 [(起, 止), ...]。"""
        rows = self._selected_rows()
        if not rows or not self._combos:
            return None
        bands = [(self._combos[i].start_cm, self._combos[i].end_cm) for i in rows]
        return rows, bands

    @staticmethod
    def _segment_count(rows: List[int]) -> int:
        """所选组合被拆成了几段连续组合。"""
        count = 0
        prev = None
        for i in rows:
            if prev is None or i != prev + 1:
                count += 1
            prev = i
        return count

    def _update_summary(self):
        if not self._combos:
            self.lbl_summary.setText("这一卷没有可裁切的组合。")
            self.btn_export.setEnabled(False)
            self.btn_export_rest.setEnabled(False)
            return
        sel = self._selection()
        avail_mm = self.spin_available.value()
        self.btn_export_rest.setEnabled(
            self.worker is None or not self.worker.isRunning())
        if sel is None:
            self.lbl_summary.setText(
                "请勾选要打印的组合：拖动可连续多选，按住 Ctrl 可点选不连续的组合。")
            self.btn_export.setEnabled(False)
            self._apply_highlight(None)
            return
        rows, bands = sel
        length_mm = sum(b - a for a, b in bands) * 10.0
        count = sum(self._combos[i].count for i in rows)
        segments = self._segment_count(rows)
        self._apply_highlight(bands)
        head = "已选 %d 个组合（%d 段）：合并用布 %.0f mm（%d 张）　可用余料 %.0f mm" % (
            len(rows), segments, length_mm, count, avail_mm)
        if length_mm > avail_mm + 1e-6:
            self.lbl_summary.setText(
                "%s　超出 %.0f mm，请减少组合或调大可用余料。" % (head, length_mm - avail_mm))
            self.btn_export.setEnabled(False)
        else:
            self.lbl_summary.setText("%s　剩余 %.0f mm，可直接导出打印。" % (head, avail_mm - length_mm))
            self.btn_export.setEnabled(True)

    def _apply_highlight(self, bands):
        if self.canvas is None:
            return
        roll_index = self.combo_roll.currentData()
        if not bands or roll_index is None:
            self.canvas.set_highlight(None)
        else:
            self.canvas.set_highlight(roll_index, spans=bands)

    def _clear_highlight(self):
        if self.canvas is not None:
            self.canvas.set_highlight(None)

    # ---------- 导出 ----------
    def _suggest_name(self, prefix: str, rows: List[int], bands) -> str:
        """按所选组合生成默认文件名：连续则用起止，多段则用段数与总长。"""
        if self._segment_count(rows) <= 1:
            return "%s-%s-%.0f~%.0fmm.tif" % (
                self.batch_name, prefix, bands[0][0] * 10.0, bands[-1][1] * 10.0)
        total_mm = sum(b - a for a, b in bands) * 10.0
        return "%s-%s-%d段-%.0fmm.tif" % (
            self.batch_name, prefix, self._segment_count(rows), total_mm)
    def _export(self):
        sel = self._selection()
        if sel is None:
            return
        rows, bands = sel
        self._start_export(bands, self._suggest_name("尾料", rows, bands))

    def _export_rest(self):
        """把未勾选的组合按顺序合并成一张 TIFF（打印到新的整卷布上）。

        剩余组合首尾相接后同样是一段连续排版，总长等于各自长度之和，
        不做可用余料校验——它通常比尾料长，用于新开一整卷打印。
        """
        if not self._combos:
            return
        selected = set(self._selected_rows())
        rows = [i for i in range(len(self._combos)) if i not in selected]
        if not rows:
            QMessageBox.information(
                self, "没有剩余组合", "已勾选全部组合，没有可导出的剩余组合。")
            return
        bands = [(self._combos[i].start_cm, self._combos[i].end_cm) for i in rows]
        self._start_export(bands, self._suggest_name("剩余", rows, bands))

    def _start_export(self, bands, default_name: str):
        if self.worker is not None and self.worker.isRunning():
            return
        roll_index = self.combo_roll.currentData()
        path, _ = QFileDialog.getSaveFileName(
            self, "导出尾料节选 TIFF", str(self.default_dir / default_name),
            "TIFF 图像 (*.tif *.tiff)", options=QFileDialog.DontConfirmOverwrite)
        if not path:
            return
        out_base = Path(path)
        if out_base.suffix.lower() in (".tif", ".tiff"):
            out_base = out_base.with_suffix("")
        self.default_dir = out_base.parent
        parent = self.parent()
        comp_index = parent.combo_comp.currentIndex() if isinstance(parent, MainWindow) else 0
        compression = ("lzw", "none", "zip")[comp_index]

        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.btn_export.setEnabled(False)
        self.btn_export_rest.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.worker = ExportSliceWorker(
            self.layout, [(roll_index, a, b) for a, b in bands],
            out_base, compression)
        self.worker.progress.connect(self._on_progress)
        self.worker.done.connect(self._on_done)
        self.worker.failed.connect(self._on_failed)
        self.worker.start()

    def _on_progress(self, pct: int, msg: str):
        self.progress.setValue(pct)
        self.lbl_summary.setText(msg)

    def _finish(self):
        self.progress.setVisible(False)
        self.btn_close.setEnabled(True)
        self._update_summary()

    def _on_done(self, result: ExportResult):
        self._finish()
        total = sum(f.size_bytes for f in result.files)
        lines = ["已导出 %d 个文件，共 %.2f MB：" % (len(result.files), total / 1e6)]
        for f in result.files:
            lines.append("  %s（%d×%d）" % (f.path.name, f.width_px, f.height_px))
        if result.warnings:
            lines.append("")
            lines.extend(result.warnings)
        box = QMessageBox(self)
        box.setWindowTitle("尾料节选导出完成")
        box.setIcon(QMessageBox.Information)
        box.setText("节选 TIFF 已导出")
        box.setInformativeText("\n".join(lines))
        open_btn = box.addButton("打开输出文件夹", QMessageBox.ActionRole)
        box.addButton("关闭", QMessageBox.AcceptRole)
        box.exec_()
        if box.clickedButton() is open_btn and result.files:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(result.files[0].path.parent)))

    def _on_failed(self, msg: str):
        self._finish()
        QMessageBox.critical(self, "尾料节选导出失败", msg[-4000:])

    def reject(self):
        if self.worker is not None and self.worker.isRunning():
            return
        self._clear_highlight()
        super().reject()

    def closeEvent(self, event):  # noqa: N802
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "正在导出", "导出尚未完成，请稍候。")
            event.ignore()
            return
        self._clear_highlight()
        super().closeEvent(event)


class MismatchDialog(QDialog):
    """尺寸校验异常确认。"""

    MODE_INCLUDE = 1
    MODE_EXCLUDE = 2

    def __init__(self, items: List[ImageItem], parent=None):
        super().__init__(parent)
        self.setWindowTitle("尺寸校验异常")
        self.resize(1020, 460)
        self.mode: Optional[int] = None

        layout = QVBoxLayout(self)
        tip = QLabel(
            "以下图稿的「文件名规格 + 10mm」与实际像素尺寸偏差超过 10mm。\n"
            "按规则暂不排入，请确认处理方式：按实际尺寸排入，或本次排除这些图。\n"
            "如需按正确尺寸排版：先取消本对话框，在左侧清单双击「尺寸(mm)」列修正后再点「开始排版」。"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        table = QTableWidget(len(items), 5)
        table.setHorizontalHeaderLabels(["编号", "文件名", "命名规格", "实际尺寸", "偏差说明"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setWordWrap(False)
        table.setColumnWidth(0, 55)
        table.setColumnWidth(1, 430)
        table.setColumnWidth(2, 130)
        table.setColumnWidth(3, 150)
        table.setColumnWidth(4, 230)
        for row, it in enumerate(items):
            expected = sorted([(it.named_w_cm or 0) + 1.0, (it.named_h_cm or 0) + 1.0])
            actual = sorted([it.actual_w_cm, it.actual_h_cm])
            diff = "短边 %+.1fmm / 长边 %+.1fmm" % ((actual[0] - expected[0]) * 10,
                                                   (actual[1] - expected[1]) * 10)
            values = [str(it.index), it.filename, it.named_text, it.actual_text, diff]
            for col, v in enumerate(values):
                cell = QTableWidgetItem(v)
                cell.setToolTip(it.filename if col == 1 else v)
                table.setItem(row, col, cell)
        layout.addWidget(table, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        b_inc = QPushButton("按实际尺寸排入")
        b_exc = QPushButton("排除这些图")
        b_cancel = QPushButton("取消")
        b_inc.setObjectName("primary")
        b_inc.clicked.connect(lambda: self._choose(self.MODE_INCLUDE))
        b_exc.clicked.connect(lambda: self._choose(self.MODE_EXCLUDE))
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_cancel)
        btns.addWidget(b_exc)
        btns.addWidget(b_inc)
        layout.addLayout(btns)

    def _choose(self, mode: int):
        self.mode = mode
        self.accept()


class FillerRemoveDialog(QDialog):
    """列出当前排版中的补图，供用户选择性删除。"""

    def __init__(self, layout: LayoutResult, parent=None):
        super().__init__(parent)
        self.setWindowTitle("删除补图")
        self.resize(580, 380)
        self.picked: List[int] = []
        v = QVBoxLayout(self)
        tip = QLabel("删除只针对当前排版中的补图，原图位置与用布长度保持不变。"
                     "按住 Ctrl/Shift 可多选。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#5b6676;")
        v.addWidget(tip)
        packed = {p.item.index for r in layout.rolls for p in r.placements}
        fillers = sorted((i for i in layout.items if i.index in layout.filler_indices),
                         key=lambda i: i.index)
        self.list = QListWidget()
        self.list.setSelectionMode(QListWidget.ExtendedSelection)
        for it in fillers:
            state = "已排入" if it.index in packed else "未排入"
            row = QListWidgetItem("「%s」  %s  %s" % (it.filename, it.actual_text, state))
            row.setData(Qt.UserRole, it.index)
            row.setToolTip(str(it.path))
            self.list.addItem(row)
        self.list.selectAll()
        v.addWidget(self.list, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        b_sel = QPushButton("删除选中")
        b_sel.setDefault(True)
        b_sel.clicked.connect(self._delete_selected)
        b_all = QPushButton("全部删除")
        b_all.clicked.connect(self._delete_all)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_sel)
        btns.addWidget(b_all)
        btns.addWidget(b_cancel)
        v.addLayout(btns)

    def _delete_selected(self):
        picked = [self.list.item(i).data(Qt.UserRole)
                  for i in range(self.list.count()) if self.list.item(i).isSelected()]
        if not picked:
            QMessageBox.information(self, "删除补图", "请先选中要删除的补图。")
            return
        self.picked = picked
        self.accept()

    def _delete_all(self):
        self.picked = [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]
        self.accept()


class ArtworkQuantityDialog(QDialog):
    """按文件设置普通图稿或补图的排版张数。"""

    def __init__(self, items: List[ImageItem], parent=None, *, filler=False):
        super().__init__(parent)
        self.setWindowTitle("补图数量" if filler else "图稿数量")
        self._spins: List[QSpinBox] = []
        v = QVBoxLayout(self)
        tip = QLabel("每个文件可设置 1～999 张。"
                     + ("补图将优先填入空档。" if filler else "确认后可在清单中双击「数量」修改，再点击「开始排版」。"))
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#5b6676;")
        v.addWidget(tip)
        table = QTableWidget(len(items), 4)
        table.setHorizontalHeaderLabels(["文件名", "尺寸(mm)", "命名规格", "数量"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setMinimumHeight(28)
        table.setColumnWidth(1, 110)
        table.setColumnWidth(2, 90)
        table.setColumnWidth(3, 80)
        for row, it in enumerate(items):
            vals = [it.filename,
                    "%.1f×%.1f" % (it.actual_w_cm * 10, it.actual_h_cm * 10),
                    it.named_text]
            for col, val in enumerate(vals):
                cell = QTableWidgetItem(val)
                if col == 0:
                    cell.setToolTip(str(it.path))
                if col in (1, 2):
                    cell.setTextAlignment(Qt.AlignCenter)
                table.setItem(row, col, cell)
            spin = QSpinBox()
            spin.setRange(1, 999)
            spin.setValue(1)
            spin.setAlignment(Qt.AlignCenter)
            table.setCellWidget(row, 3, spin)
            self._spins.append(spin)
        v.addWidget(table, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        b_ok = QPushButton("确定")
        b_ok.setDefault(True)
        b_ok.clicked.connect(self.accept)
        btns.addWidget(b_cancel)
        btns.addWidget(b_ok)
        v.addLayout(btns)
        self._fit_to_content(table, items)

    def _fit_to_content(self, table: QTableWidget, items: List[ImageItem]):
        """按文件名长度与行数自适应窗口大小：内容完整显示，行少时不留大片空白。"""
        metrics = QFontMetrics(table.font())
        name_w = max((metrics.horizontalAdvance(it.filename) for it in items), default=0) + 28
        margins = self.layout().contentsMargins()
        screen = QApplication.primaryScreen().availableGeometry()

        # 文件名列按内容加宽（上限 640px，超长名称仍可通过悬停查看完整路径）
        fixed_w = 110 + 90 + 80
        chrome_w = 2 * table.frameWidth() + 4
        max_table_w = int(screen.width() * 0.9) - margins.left() - margins.right()
        name_w = min(max(name_w, 220), 640, max(220, max_table_w - fixed_w - chrome_w))

        # 高度按实际行数计算，行数过多时限制在屏幕内并显示滚动条
        row_h = table.verticalHeader().defaultSectionSize()
        content_h = max(table.horizontalHeader().height(), 28) + row_h * len(items) \
            + 2 * table.frameWidth()
        max_table_h = max(160, int(screen.height() * 0.55))
        scroll_w = table.verticalScrollBar().sizeHint().width() if content_h > max_table_h else 0

        table.setMinimumWidth(name_w + fixed_w + chrome_w + scroll_w)
        table.setFixedHeight(min(content_h, max_table_h))
        self.adjustSize()

    @property
    def quantities(self) -> List[int]:
        return [s.value() for s in self._spins]


class ArtworkSizeDialog(QDialog):
    """手动修正一张图稿的排版尺寸（按命名规格 + 10mm 出血）。

    尺寸只决定排版占位；图稿本身按等比缩放放进格子并居中，缩小的部分留白
    （不打图），既不裁切任何内容（含原图黑边），也不拉伸变形、不改颜色。
    """

    def __init__(self, item: ImageItem, parent=None):
        super().__init__(parent)
        self.item = item
        self.override = bool(item.size_override)
        self._scale_dev = 0.0
        self.setWindowTitle("修正图稿尺寸")
        self.resize(660, 280)

        pixel_w_cm, pixel_h_cm = item.pixel_size_cm
        self._pixel_mm = (round(pixel_w_cm * 10.0, 1), round(pixel_h_cm * 10.0, 1))
        named_mm = self._named_mm()
        if item.size_override:          # 已修正过：默认沿用当前修正值
            start = (round(item.actual_w_cm * 10.0, 1), round(item.actual_h_cm * 10.0, 1))
        elif named_mm is not None and item.mismatch:
            start = named_mm             # 命名规格 + 10mm 出血（如 22×55 → 23×56cm）
        else:
            start = self._pixel_mm

        v = QVBoxLayout(self)
        named_plain = None
        if named_mm is not None:
            named_plain = (round((item.named_w_cm + BLEED_TOTAL_CM) * 10.0, 1),
                           round((item.named_h_cm + BLEED_TOTAL_CM) * 10.0, 1))
        named_note = "未识别"
        if named_plain is not None:
            named_note = "%.0f×%.0f mm" % named_plain
            if named_plain != named_mm:
                named_note += "，按图稿方向为 %.0f×%.0f mm" % named_mm
        info = QLabel(
            "文件：%s\n"
            "像素：%d×%d（%.0f×%.0f dpi）→ 像素换算 %s\n"
            "命名规格：%s（+10mm 出血 = %s）"
            % (item.filename, item.width_px, item.height_px, item.dpi_x, item.dpi_y,
               item.pixel_text, item.named_text, named_note))
        info.setWordWrap(True)
        info.setStyleSheet("color:#5b6676;")
        v.addWidget(info)

        row = QHBoxLayout()
        row.addWidget(QLabel("排版尺寸"))
        self.spin_w = QDoubleSpinBox()
        self.spin_h = QDoubleSpinBox()
        for spin, value in ((self.spin_w, start[0]), (self.spin_h, start[1])):
            spin.setRange(1.0, 100000.0)
            spin.setDecimals(1)
            spin.setSuffix(" mm")
            spin.setValue(value)
            spin.setAlignment(Qt.AlignCenter)
        row.addWidget(self.spin_w)
        row.addWidget(QLabel("×"))
        row.addWidget(self.spin_h)
        row.addStretch(1)
        v.addLayout(row)

        self.lbl_scale = QLabel("")
        self.lbl_scale.setWordWrap(True)
        v.addWidget(self.lbl_scale)
        self.spin_w.valueChanged.connect(self._update_scale_hint)
        self.spin_h.valueChanged.connect(self._update_scale_hint)
        self._update_scale_hint()

        tip = QLabel(
            "排版按该尺寸占位，图稿按格子贴满输出（图案尺寸 = 排版尺寸）。"
            "若与原图比例不一致，横向与纵向缩放倍数会有差别，变形幅度见上。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#5b6676;")
        v.addWidget(tip)
        v.addStretch(1)

        btns = QHBoxLayout()
        b_named = QPushButton(
            "按命名规格 %.0f×%.0f" % named_mm if named_mm else "按命名规格")
        b_named.setEnabled(named_mm is not None)
        b_named.setToolTip("命名为 %s，加 10mm 出血（每边 5mm）后的正确排版尺寸" % item.named_text)
        b_named.clicked.connect(lambda: self._fill(named_mm))
        b_pixel = QPushButton("恢复实际尺寸")
        b_pixel.setToolTip("还原为按像素与 DPI 换算出的原始尺寸")
        b_pixel.clicked.connect(lambda: self._fill(self._pixel_mm))
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        b_ok = QPushButton("确定")
        b_ok.setDefault(True)
        b_ok.clicked.connect(self.accept)
        btns.addStretch(1)
        btns.addWidget(b_named)
        btns.addWidget(b_pixel)
        btns.addWidget(b_cancel)
        btns.addWidget(b_ok)
        v.addLayout(btns)

    def _update_scale_hint(self):
        """显示图稿被横向/纵向缩放的倍数，比例差较大时提醒变形幅度。"""
        pw, ph = self._pixel_mm
        w = self.spin_w.value()
        h = self.spin_h.value()
        if pw <= 0 or ph <= 0 or w <= 0 or h <= 0:
            self.lbl_scale.clear()
            return
        sx, sy = w / pw, h / ph
        dev = abs(sx / sy - 1.0) * 100.0
        text = ("图稿缩放：横向 ×%.3f　纵向 ×%.3f（相对原图像素尺寸 %s）"
                % (sx, sy, self.item.pixel_text))
        if dev >= 1.0:
            text += "　→ 横纵不等比 %.1f%%，图案会被轻微拉伸" % dev
            self.lbl_scale.setStyleSheet("color:#b26a00;")
        else:
            text += "　→ 基本等比，无明显变形"
            self.lbl_scale.setStyleSheet("color:#5b6676;")
        self.lbl_scale.setText(text)
        self._scale_dev = dev

    def _fill(self, mm):
        if mm is None:
            return
        self.spin_w.setValue(mm[0])
        self.spin_h.setValue(mm[1])

    def _named_mm(self):
        """命名规格 + 10mm 出血（每边 5mm），按图稿实际摆放方向给出。

        命名规格的宽高顺序不一定等于图稿方向（如命名 22×55、图稿是横放的
        590×230）。这里按图稿方向输出同一个矩形，保证排版旋转后渲染仍然正确。
        """
        if self.item.named_w_cm is None or self.item.named_h_cm is None:
            return None
        w = round((self.item.named_w_cm + BLEED_TOTAL_CM) * 10.0, 1)
        h = round((self.item.named_h_cm + BLEED_TOTAL_CM) * 10.0, 1)
        pixel_w, pixel_h = self.item.pixel_size_cm
        if (w >= h) != (pixel_w >= pixel_h):
            w, h = h, w
        return (w, h)

    @property
    def size_cm(self) -> Tuple[float, float]:
        return (round(self.spin_w.value() / 10.0, 2), round(self.spin_h.value() / 10.0, 2))

    def accept(self):
        w = round(self.spin_w.value(), 1)
        h = round(self.spin_h.value(), 1)
        self.override = (abs(w - self._pixel_mm[0]) > 0.05
                         or abs(h - self._pixel_mm[1]) > 0.05)
        super().accept()


THUMB_BUCKETS = (96, 160, 256, 384, 512, 768, 1024, 1536, 2048, 3072)


def _bucket_for(px: float) -> int:
    """把需要的像素尺寸向上取到固定档位，便于缓存复用。"""
    for b in THUMB_BUCKETS:
        if b >= px:
            return b
    return THUMB_BUCKETS[-1]


class _ThumbCache:
    """缩略图 LRU 缓存（主线程持有 QPixmap）。"""

    def __init__(self, budget_bytes: int = 256 * 1024 * 1024):
        self.budget = budget_bytes
        self._items: "OrderedDict[tuple, QPixmap]" = OrderedDict()
        self._bytes = 0

    def get(self, key) -> Optional[QPixmap]:
        pix = self._items.get(key)
        if pix is not None:
            self._items.move_to_end(key)
        return pix

    def put(self, key, pix: QPixmap):
        old = self._items.pop(key, None)
        if old is not None:
            self._bytes -= old.width() * old.height() * 4
        self._items[key] = pix
        self._bytes += pix.width() * pix.height() * 4
        while self._bytes > self.budget and len(self._items) > 1:
            _, evicted = self._items.popitem(last=False)
            self._bytes -= evicted.width() * evicted.height() * 4

    def clear(self):
        self._items.clear()
        self._bytes = 0


class ThumbnailLoader(QThread):
    """后台线程：按请求尺寸生成缩略图，不阻塞界面。"""

    loaded = pyqtSignal(object, object)   # key, QImage 或 None

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queue: "queue.Queue" = queue.Queue()
        self._pending = set()
        self._stop = threading.Event()

    def request(self, key, path: Path, rotated: bool, size: int):
        if key in self._pending:
            return
        self._pending.add(key)
        self._queue.put((key, Path(path), rotated, size))

    def stop(self):
        self._stop.set()
        self._queue.put(None)

    def run(self):
        while not self._stop.is_set():
            item = self._queue.get()
            if item is None:
                break
            key, path, rotated, size = item
            image = None
            try:
                image = self._load(path, rotated, size)
            except Exception:  # noqa: BLE001
                image = None
            self._pending.discard(key)
            if not self._stop.is_set():
                self.loaded.emit(key, image)

    @staticmethod
    def _load(path: Path, rotated: bool, size: int) -> QImage:
        with Image.open(path) as im:
            # JPEG 先按 1/2、1/4、1/8 抽样解码，显著降低大图缩略图耗时
            if im.format == "JPEG":
                box = (max(size, 64) * 2, max(size, 64) * 2)
                im.draft("RGB", box)
            im = ImageOps.exif_transpose(im)
            if rotated:
                im = im.transpose(Image.Transpose.ROTATE_90)
            im = image_to_srgb(im)
            im.thumbnail((size, size), Image.Resampling.LANCZOS)
            data = im.tobytes("raw", "RGB")
            qimg = QImage(data, im.width, im.height, im.width * 3,
                          QImage.Format_RGB888)
            return qimg.copy()


class PreviewCanvas(QWidget):
    selectionChanged = pyqtSignal(int)

    MIN_SCALE = 0.1      # px/cm（内部）
    MAX_SCALE = 24.0
    DEFAULT_SCALE = 4.5  # px/cm，即 0.45 px/mm，预览默认显示比例

    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout_result: Optional[LayoutResult] = None
        self.scale = self.DEFAULT_SCALE  # 每 cm 像素数（内部）
        self.setMouseTracking(True)
        self._hits = []
        self.select_printed_mode = False
        self.selected_printed = set()
        self.show_combinations = False          # 显示组合分界线与每段用布长
        self.highlight_ranges = None            # (卷序号, [(起点 cm, 终点 cm), ...])
        self._rubber_origin = None   # 框选起点（画布坐标）
        self._rubber_current = None  # 框选终点（画布坐标）
        self._rubber_subtract = False
        self._thumbs = _ThumbCache()
        self._loader: Optional[ThumbnailLoader] = None
        self._failed = set()
        self._panning = False
        self._pan_pos = None
        self._off_x = 0.0      # 画布比卷面宽时，把卷面水平居中
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    # ---------- 缩略图 ----------
    def _ensure_loader(self) -> ThumbnailLoader:
        if self._loader is None:
            self._loader = ThumbnailLoader(self)
            self._loader.loaded.connect(self._on_thumb_loaded)
            self._loader.start()
        return self._loader

    def _pixmap_for(self, pl, w_px: float, h_px: float) -> Optional[QPixmap]:
        dpr = self.devicePixelRatioF()
        bucket = _bucket_for(max(w_px, h_px) * dpr)
        # 预览按实际卷料方向竖向摆放：屏幕上的宽高就是放置宽高，
        # 因此只有排版时旋转 90° 的图稿才需要转置，与导出到布面的方向一致。
        disp_rotated = pl.rotated
        key = (str(pl.item.path), disp_rotated, bucket)
        pix = self._thumbs.get(key)
        if pix is not None or key in self._failed:
            return pix
        self._ensure_loader().request(key, pl.item.path, disp_rotated, bucket)
        return None

    def _on_thumb_loaded(self, key, image):
        if image is None:
            self._failed.add(key)
            return
        self._thumbs.put(key, QPixmap.fromImage(image))
        self.update()

    def shutdown(self):
        if self._loader is not None:
            self._loader.stop()
            self._loader.wait(3000)
            self._loader = None

    def set_layout(self, layout: Optional[LayoutResult]):
        self.select_printed_mode = False
        self.selected_printed.clear()
        self._rubber_origin = None
        self._rubber_current = None
        self.selectionChanged.emit(0)
        if layout is None:
            self._thumbs.clear()
            self._failed.clear()
        elif self.layout_result is None or layout.folder != self.layout_result.folder:
            self._thumbs.clear()
            self._failed.clear()
        self.layout_result = layout
        self._refresh_size()

    def set_scale(self, scale: float):
        new = max(self.MIN_SCALE, min(self.MAX_SCALE, scale))
        if abs(new - self.scale) < 1e-9:
            return
        self.scale = new
        self._refresh_size()

    def set_show_combinations(self, enabled: bool):
        """显示/隐藏组合分界与每个组合的用布长度。"""
        self.show_combinations = bool(enabled)
        self.update()

    def set_highlight(self, roll_index=None, start_cm=None, end_cm=None, spans=None):
        """高亮尾料节选将要导出的组合（可多段，跳过未选区域）。"""
        ranges: List[Tuple[float, float]] = []
        if spans is not None:
            ranges = [(float(a), float(b)) for a, b in spans if b - a > 1e-6]
        elif start_cm is not None and end_cm is not None and end_cm > start_cm:
            ranges = [(float(start_cm), float(end_cm))]
        if roll_index is None or not ranges:
            self.highlight_ranges = None
        else:
            self.highlight_ranges = (int(roll_index), ranges)
        self.update()

    # ---------- 缩放与平移 ----------
    def _scroll_area(self):
        w = self.parentWidget()
        while w is not None and not isinstance(w, QScrollArea):
            w = w.parentWidget()
        return w

    def zoom_at(self, new_scale: float, pos):
        """以 pos（画布坐标）为锚点缩放，保持该处内容不移动。"""
        new = max(self.MIN_SCALE, min(self.MAX_SCALE, new_scale))
        old = self.scale
        if abs(new - old) < 1e-9:
            return
        sa = self._scroll_area()
        if sa is None:
            self.set_scale(new)
            return
        hbar = sa.horizontalScrollBar()
        vbar = sa.verticalScrollBar()
        anchor_x = pos.x() - hbar.value()
        anchor_y = pos.y() - vbar.value()
        cm_x = max(0.0, pos.x() - self._off_x) / old
        cm_y = pos.y() / old
        self.scale = new
        self._refresh_size()
        hbar.setValue(int(round(cm_x * new + self._off_x - anchor_x)))
        vbar.setValue(int(round(cm_y * new - anchor_y)))

    def wheelEvent(self, event):  # noqa: N802
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.18 ** (delta / 120.0)
        self.zoom_at(self.scale * factor, event.pos())
        event.accept()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            if self.select_printed_mode:
                # 按下先记录起点：松开时若几乎没有移动则视为单击，否则框选。
                self._rubber_origin = event.pos()
                self._rubber_current = event.pos()
                self._rubber_subtract = bool(
                    event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier))
                self.setCursor(Qt.CrossCursor)
                QToolTip.hideText()
                event.accept()
                return
            self._panning = True
            self._pan_pos = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            QToolTip.hideText()
            event.accept()

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        if self.select_printed_mode and self._rubber_origin is not None:
            origin = self._rubber_origin
            current = self._rubber_current or origin
            self._rubber_origin = None
            self._rubber_current = None
            rect = QRectF(min(origin.x(), current.x()), min(origin.y(), current.y()),
                          abs(origin.x() - current.x()), abs(origin.y() - current.y()))
            if rect.width() < 4 and rect.height() < 4:
                # 单击：切换该图稿的选中状态（与原有行为一致）。
                self._toggle_printed_at(origin)
            else:
                self._apply_rubber_selection(rect, self._rubber_subtract)
            self.setCursor(Qt.CrossCursor)
            event.accept()
            return
        if self._panning:
            self._panning = False
            self.setCursor(Qt.ArrowCursor)
            event.accept()

    def _toggle_printed_at(self, pos):
        for rect, pl, _ in reversed(self._hits):
            if rect.contains(pos.x(), pos.y()):
                key = pl.item.index
                if key in self.selected_printed:
                    self.selected_printed.remove(key)
                else:
                    self.selected_printed.add(key)
                self.selectionChanged.emit(len(self.selected_printed))
                self.update()
                return

    def _apply_rubber_selection(self, rect: QRectF, subtract: bool):
        for hit_rect, pl, _ in self._hits:
            if not hit_rect.intersects(rect):
                continue
            key = pl.item.index
            if subtract:
                self.selected_printed.discard(key)
            else:
                self.selected_printed.add(key)
        self.selectionChanged.emit(len(self.selected_printed))
        self.update()

    MARGIN = 18
    HEADER_H = 26
    ROLL_GAP = 22
    GUTTER = 44          # 右侧卷长刻度文字预留

    def _refresh_size(self):
        if not self.layout_result or not self.layout_result.rolls:
            self.resize(QSize(900, 520))
            self.update()
            return
        rolls = self.layout_result.rolls
        max_w = max(r.width_cm for r in rolls)
        total_h = self.MARGIN * 2 + len(rolls) * self.HEADER_H \
            + (len(rolls) - 1) * self.ROLL_GAP \
            + sum((r.max_length_cm if self.layout_result.page_mode else r.used_length_cm) for r in rolls) * self.scale
        # 最小宽度保证卷头标题与右侧刻度文字能完整显示；多余宽度用于水平居中
        need = int(self.MARGIN * 2 + max_w * self.scale + self.GUTTER)
        width = max(need, 600)
        self._off_x = (width - need) / 2.0
        self.resize(QSize(width, max(int(total_h), 300)))
        self.update()

    def fit_scale(self, avail_w: int, avail_h: int, used_only: bool = True) -> float:
        """按视口尺寸计算「适应窗口」的缩放。

        used_only=True 时只按实际用布长度（多卷为各卷用布之和）适配，
        卷尾未使用的空白不占视图，避免把 30m 卷长算进去显得排得松。
        """
        if not self.layout_result or not self.layout_result.rolls:
            return self.scale
        rolls = self.layout_result.rolls
        max_w = max(r.width_cm for r in rolls)
        if used_only and not self.layout_result.page_mode:
            sum_len = sum(r.used_length_cm for r in rolls)
        else:
            sum_len = sum(r.max_length_cm for r in rolls)
        extra_h = self.MARGIN * 2 + len(rolls) * self.HEADER_H \
            + (len(rolls) - 1) * self.ROLL_GAP + 12
        sw = (avail_w - self.MARGIN * 2 - self.GUTTER) / max(max_w, 1.0)
        sh = (avail_h - extra_h) / max(sum_len, 1.0)
        return max(self.MIN_SCALE, min(self.MAX_SCALE, min(sw, sh)))

    def sizeHint(self) -> QSize:
        return self.size()

    def _draw_empty(self, p: QPainter):
        p.fillRect(self.rect(), QColor("#ffffff"))
        p.setPen(QColor("#9aa4b2"))
        f = QFont("Microsoft YaHei UI", 12)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter,
                   "请选择批次文件夹，点击「开始排版」\n排版完成后这里显示整卷预览")

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        if not self.layout_result or not self.layout_result.rolls:
            self._draw_empty(p)
            return

        p.fillRect(self.rect(), QColor("#ffffff"))
        self._hits = []
        margin = self.MARGIN
        gutter = self.GUTTER
        x0 = margin + self._off_x
        y = margin
        font_small = QFont("Microsoft YaHei UI", 8)
        font_label = QFont("Microsoft YaHei UI", 8, QFont.Bold)
        fm_label = QFontMetrics(font_label)
        fm_small = QFontMetrics(font_small)

        # 只渲染当前可见区域（滚动时不会加载整卷缩略图）
        visible = QRectF(self.visibleRegion().boundingRect())
        if visible.isEmpty():
            visible = QRectF(event.rect())
        visible = visible.adjusted(-4, -4, 4, 4)

        # 卷料竖向摆放：卷宽横向，卷长沿竖直方向向下延伸
        # 预览只铺到实际用布长度，卷尾未用空白不画出来，避免误判排得松。
        for roll in self.layout_result.rolls:
            roll_w = roll.width_cm * self.scale
            roll_h = (roll.max_length_cm if self.layout_result.page_mode else roll.used_length_cm) * self.scale
            p.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
            p.setPen(QColor("#1f2a37"))
            header = "第 %d 卷　%d 张　利用率 %s　用布 %.1f mm（卷长上限 %.0f mm）" % (
                roll.index, len(roll.placements), _fmt_util(roll.utilization_used),
                roll.used_length_cm * 10.0, roll.max_length_cm * 10.0)
            if self.layout_result.page_mode:
                header = "第 %d 页　%d 张　利用率 %s　用布 %.1f mm / 页面 %.0f mm" % (
                    roll.index, len(roll.placements),
                    _fmt_util(roll.utilization_used),
                    roll.used_length_cm * 10.0, roll.max_length_cm * 10.0)
            p.drawText(QRectF(x0, y, max(roll_w + gutter, 600), self.HEADER_H - 6),
                       Qt.AlignLeft | Qt.AlignVCenter, header)

            top = y + self.HEADER_H
            p.fillRect(QRectF(x0, top, roll_w, roll_h), QColor("#fbfcfe"))
            p.setPen(QPen(QColor("#c3cad6"), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(x0, top, roll_w, roll_h))

            # 已用布面区域（卷长方向上端）
            used_h = roll.used_length_cm * self.scale
            p.fillRect(QRectF(x0, top, roll_w, used_h), QColor("#f0f4fb"))

            # 尾料节选高亮（先铺底色，图稿仍画在上面，避免遮挡花型判断）
            if self.highlight_ranges and self.highlight_ranges[0] == roll.index:
                for hs, he in self.highlight_ranges[1]:
                    p.fillRect(QRectF(x0, top + hs * self.scale, roll_w,
                                      max(1.0, (he - hs) * self.scale)),
                               QColor(37, 99, 235, 38))

            # 每 1m（1000mm）刻度：沿卷长方向竖向排布，文字放在右侧留白
            p.setFont(font_small)
            step = 100.0
            t = 0.0
            while t <= roll.used_length_cm + 0.01:
                py = top + t * self.scale
                tick = 7 if (int(t) % 500 != 0) else 12
                p.setPen(QPen(QColor("#b3bcc9"), 1))
                p.drawLine(int(x0 + roll_w - tick), int(py), int(x0 + roll_w), int(py))
                if int(t) % 500 == 0:
                    p.setPen(QColor("#7a8595"))
                    p.drawText(QRectF(x0 + roll_w + 3, py - 6, 55, 12),
                               Qt.AlignLeft | Qt.AlignVCenter, "%dmm" % int(t * 10))
                t += step

            # 用布结束线（水平横线）
            if roll.used_length_cm < roll.max_length_cm:
                uy = top + used_h
                pen = QPen(QColor("#2563eb"), 1, Qt.DashLine)
                p.setPen(pen)
                p.drawLine(int(x0), int(uy), int(x0 + roll_w), int(uy))

            # 图稿块（只绘制可见区域；缩略图后台按需加载并缓存）
            # 屏幕坐标与放置坐标一一对应：X=卷宽方向，Y=卷长方向（向下）。
            for pl in roll.placements_sorted():
                rx = x0 + pl.x_cm * self.scale
                ry = top + pl.y_cm * self.scale
                rw = pl.w_cm * self.scale
                rh = pl.h_cm * self.scale
                rect = QRectF(rx, ry, rw, rh)
                self._hits.append((rect, pl, roll))
                if rw < 1 or rh < 1 or not rect.intersects(visible):
                    continue

                pix = self._pixmap_for(pl, rw, rh)
                if pix is not None:
                    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
                    p.drawPixmap(rect, pix, QRectF(pix.rect()))
                else:
                    color = QColor(PALETTE[(pl.item.index - 1) % len(PALETTE)])
                    fill = QColor(color)
                    fill.setAlpha(170)
                    p.fillRect(rect, fill)

                is_filler = (self.layout_result is not None
                             and pl.item.index in self.layout_result.filler_indices)
                color = QColor("#d97706") if is_filler else QColor(PALETTE[(pl.item.index - 1) % len(PALETTE)])
                p.setPen(QPen(color.darker(150), 1))
                p.setBrush(Qt.NoBrush)
                p.drawRect(rect)

                if pl.item.index in self.selected_printed:
                    p.fillRect(rect, QColor(220, 38, 38, 95))
                    p.setPen(QPen(QColor('#dc2626'), 3))
                    p.drawRect(rect.adjusted(1, 1, -1, -1))

                # 编号角标（保留标注，尽量少遮挡花型）；补图用橙色「补」标出
                if rw > 20 and rh > 12:
                    label = ("补%d" % pl.item.index) if is_filler else ("#%d" % pl.item.index)
                    bw = min(fm_label.horizontalAdvance(label) + 8, rw - 4)
                    bh = min(fm_label.height(), rh - 4)
                    badge = QRectF(rx + 2, ry + 2, bw, bh)
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(255, 237, 213, 235) if is_filler else QColor(255, 255, 255, 210))
                    p.drawRoundedRect(badge, 3, 3)
                    p.setBrush(Qt.NoBrush)
                    p.setPen(QColor("#b45309") if is_filler else QColor("#1b2430"))
                    p.setFont(font_label)
                    p.drawText(badge, Qt.AlignCenter, label)

                # 放置尺寸 + 旋转标记（宽×高与屏幕上看到的方向一致）
                text = "%.0f×%.0f mm" % (pl.w_cm * 10, pl.h_cm * 10)
                if pl.rotated:
                    text += " ↻"
                sh = fm_small.height() + 1
                if rh > sh + 10 and rw >= fm_small.horizontalAdvance(text) + 4:
                    strip = QRectF(rx, ry + rh - sh, rw, sh)
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(255, 255, 255, 200))
                    p.drawRect(strip)
                    p.setBrush(Qt.NoBrush)
                    p.setPen(QColor("#334155"))
                    p.setFont(font_small)
                    p.drawText(strip, Qt.AlignHCenter | Qt.AlignVCenter, text)

            # 组合分段：红线 = 可整幅横切的组合分界，标签显示该组合的用布长
            if self.show_combinations:
                combos = roll.combinations()
                p.setFont(font_label)
                for c in combos:
                    if c.end_cm < roll.used_length_cm - 0.01:
                        cy = top + c.end_cm * self.scale
                        p.setPen(QPen(QColor("#dc2626"), 1, Qt.DashLine))
                        p.drawLine(int(x0), int(cy), int(x0 + roll_w), int(cy))
                    cy0 = top + c.start_cm * self.scale
                    band_h = c.length_cm * self.scale
                    if band_h < 16 or roll_w < 70:
                        continue
                    label = "组合%d · %.0fmm · %d张" % (c.index, c.length_mm, c.count)
                    bw = min(fm_label.horizontalAdvance(label) + 10, roll_w - 6)
                    badge = QRectF(x0 + 3, cy0 + 2, bw, fm_label.height() + 2)
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(254, 226, 226, 235))
                    p.drawRoundedRect(badge, 3, 3)
                    p.setBrush(Qt.NoBrush)
                    p.setPen(QColor("#b91c1c"))
                    p.drawText(badge, Qt.AlignCenter, label)
            if self.highlight_ranges and self.highlight_ranges[0] == roll.index:
                p.setPen(QPen(QColor("#2563eb"), 2))
                p.setBrush(Qt.NoBrush)
                for hs, he in self.highlight_ranges[1]:
                    hr = QRectF(x0, top + hs * self.scale, roll_w,
                                max(1.0, (he - hs) * self.scale))
                    p.drawRect(hr)

            y = top + roll_h + self.ROLL_GAP

        # 图例说明
        p.setFont(font_small)
        p.setPen(QColor("#7a8595"))
        legend = ("卷宽横向、卷长向下（0 在卷头）；蓝线 = 实际用布长度；↻ = 图稿旋转 90°；"
                  "滚轮缩放、按住左键拖动平移")
        if self.show_combinations:
            legend += "；红色虚线 = 组合可裁切分界（组合内用布长度见标签）"
        p.drawText(QRectF(x0, y - 4, 1600, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   legend)

        # 选择模式：框选矩形（提示条由滚动视口上的 QLabel 固定显示）
        if self.select_printed_mode:
            if self._rubber_origin is not None and self._rubber_current is not None:
                o, c = self._rubber_origin, self._rubber_current
                band = QRectF(min(o.x(), c.x()), min(o.y(), c.y()),
                              abs(o.x() - c.x()), abs(o.y() - c.y()))
                p.setBrush(QColor(37, 99, 235, 45))
                p.setPen(QPen(QColor("#2563eb"), 1, Qt.DashLine))
                p.drawRect(band)
                p.setBrush(Qt.NoBrush)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._rubber_origin is not None:
            if event.buttons() & Qt.LeftButton:
                self._rubber_current = event.pos()
                self.update()
            return
        if self._panning and self._pan_pos is not None:
            d = event.pos() - self._pan_pos
            self._pan_pos = event.pos()
            sa = self._scroll_area()
            if sa is not None:
                sa.horizontalScrollBar().setValue(
                    sa.horizontalScrollBar().value() - d.x())
                sa.verticalScrollBar().setValue(
                    sa.verticalScrollBar().value() - d.y())
            return

        pos = event.pos()
        for rect, pl, roll in self._hits:
            if rect.contains(pos.x(), pos.y()):
                text = ("#%d  %s\n实际尺寸 %.2f×%.2f mm\n放置尺寸 %.2f×%.2f mm（%s）\n"
                        "位置 X(卷宽)=%.2f mm, Y(卷长)=%.2f mm（第 %d 卷）\n文件：%s"
                        % (pl.item.index, pl.item.named_text,
                           pl.item.actual_w_cm * 10, pl.item.actual_h_cm * 10,
                           pl.w_cm * 10, pl.h_cm * 10, "旋转90°" if pl.rotated else "未旋转",
                           pl.x_cm * 10, pl.y_cm * 10, roll.index, pl.item.filename))
                QToolTip.showText(event.globalPos(), text, self)
                if not self.select_printed_mode:
                    self.setCursor(Qt.PointingHandCursor)
                return
        self.setCursor(Qt.CrossCursor if self.select_printed_mode else Qt.ArrowCursor)
        QToolTip.hideText()


class BatchFolderDialog(QFileDialog):
    def __init__(self, parent, directory):
        super().__init__(parent, "选择批次文件夹", directory)
        # Windows 原生目录选择器隐藏所有文件。
        self.setOption(QFileDialog.DontUseNativeDialog)
        self.setOption(QFileDialog.DontResolveSymlinks)
        self.setFileMode(QFileDialog.Directory)
        self.setOption(QFileDialog.ShowDirsOnly, False)
        self.setNameFilter("图稿 (*.jpg *.jpeg *.png)")
        self.setLabelText(QFileDialog.Accept, "选择文件夹")
        self.setLabelText(QFileDialog.Reject, "取消")
        self.preview = QLabel()
        self.preview.setFixedSize(240, 260)
        self.preview.setAlignment(Qt.AlignCenter)
        grid = self.layout()
        grid.addWidget(self.preview, 1, grid.columnCount())
        self.currentChanged.connect(self.show_preview)
        self.findChild(QTreeView).selectionModel().selectionChanged.connect(
            lambda: QTimer.singleShot(0, self._keep_folder_selected))
        self.directoryEntered.connect(self.show_preview)
        self.show_preview(directory)
        self.resize(920, 540)

    def _keep_folder_selected(self):
        # Qt 的列表和详细视图共用选择模型。预览文件后仍允许确认当前目录。
        paths = self.selectedFiles()
        if paths and Path(paths[0]).is_file():
            self.findChild(QTreeView).clearSelection()
            self.findChild(QLineEdit, "fileNameEdit").clear()

    def show_preview(self, path):
        if Path(path).suffix.lower() not in SUPPORTED_EXTS or not Path(path).is_file():
            self.preview.setText("单击图稿查看预览")
            return
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid():
            reader.setScaledSize(size.scaled(230, 230, Qt.KeepAspectRatio))
            image = reader.read()
            if not image.isNull():
                self.preview.setPixmap(QPixmap.fromImage(image))
                return
        self.preview.setText("无法预览这张图稿")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.scan_result: Optional[ScanResult] = None
        self.layout_result: Optional[LayoutResult] = None
        self.export_result: Optional[ExportResult] = None
        self.layout_worker: Optional[LayoutWorker] = None
        self._layout_started_at: Optional[float] = None
        self.reference_worker: Optional[ReferenceImportWorker] = None
        self.export_worker: Optional[ExportWorker] = None
        self._last_dir = str(Path.home())
        self._pending_fillers: List[ImageItem] = []
        self._oversized: List[ImageItem] = []
        self._fillers_use_tail = False
        self._sel_export_span = None      # 当前框选可导出的 (卷号, [(起点 cm, 终点 cm), ...])
        self._rest_export_info = None     # 未选图稿的合并导出信息 (segments, 张数, 总长 mm)

        self.setWindowTitle("图稿自动智能排版 v%s" % __version__)
        self.resize(1420, 920)
        self.setMinimumSize(1020, 680)
        self._build_ui()
        self._apply_style()
        _WINDOWS.append(self)

    # ---------------- UI ----------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 8)
        root.setSpacing(8)

        # 第一行：批次
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.btn_choose = QPushButton("选择批次文件夹")
        self.btn_choose.setToolTip("查看文件夹中的图稿，确认后用该文件夹替换当前批次")
        self.btn_choose.clicked.connect(self.choose_folder)
        self.btn_choose.setToolTip("左键选择批次文件夹，右键打开带图稿预览的选择窗口")
        self.btn_choose.setContextMenuPolicy(Qt.CustomContextMenu)
        self.btn_choose.customContextMenuRequested.connect(self.choose_folder_with_preview)
        self.btn_choose_files = QPushButton("选择图稿文件")
        self.btn_choose_files.setToolTip("选择 JPG/PNG 图稿追加到当前批次，再点击「开始排版」一起重排。已添加的图稿请双击清单中的「数量」修改张数。")
        self.btn_choose_files.clicked.connect(self.choose_files)
        self.edit_path = QLineEdit()
        self.edit_path.setReadOnly(True)
        self.edit_path.setPlaceholderText("请选择批次文件夹，或直接选择一个/几个图稿文件")
        row1.addWidget(self.btn_choose)
        row1.addWidget(self.btn_choose_files)
        row1.addWidget(self.edit_path, 1)
        self.btn_fill = QPushButton("上传补图…")
        self.btn_fill.setToolTip("选择可参与印刷的图稿，只填入当前卷内空档")
        self.btn_fill.setEnabled(False)
        self.btn_fill.clicked.connect(self.upload_fillers)
        row1.addWidget(self.btn_fill)
        self.btn_remove_fill = QPushButton("删除补图…")
        self.btn_remove_fill.setMinimumWidth(92)
        self.btn_remove_fill.setToolTip("删除误传的补图；原图位置与用布长度不变")
        self.btn_remove_fill.setEnabled(False)
        self.btn_remove_fill.clicked.connect(self.delete_fillers)
        row1.addWidget(self.btn_remove_fill)
        root.addLayout(row1)

        # 第二行：参数与操作
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("卷宽"))
        self.combo_width = QComboBox()
        self.combo_width.addItems(["1440 mm", "1441 mm", "1620 mm", "1625 mm"])
        self.combo_width.setEditable(True)
        self.combo_width.setFixedWidth(100)
        saved_width = QSettings("AutoLayoutTool", "图稿自动智能排版").value("roll_width", "1440 mm", type=str)
        if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*(?:mm)?\s*", saved_width, re.IGNORECASE) and _parse_width_cm(saved_width) > 0:
            self.combo_width.setCurrentText(saved_width)
        self.combo_width.activated.connect(self._save_roll_width)
        self.combo_width.lineEdit().editingFinished.connect(self._save_roll_width)
        row2.addWidget(self.combo_width)
        row2.addWidget(QLabel("卷长"))
        self.spin_length = QDoubleSpinBox()
        self.spin_length.setRange(100.0, 200000.0)
        self.spin_length.setDecimals(0)
        self.spin_length.setSingleStep(1000.0)
        saved_length = QSettings("AutoLayoutTool", "图稿自动智能排版").value(
            "roll_length", 30000.0, type=float)
        if self.spin_length.minimum() <= saved_length <= self.spin_length.maximum():
            self.spin_length.setValue(saved_length)
        else:
            self.spin_length.setValue(30000.0)
        self.spin_length.valueChanged.connect(self._save_roll_length)
        self.spin_length.setSuffix(" mm")
        self.spin_length.setFixedWidth(114)
        self.spin_length.setToolTip("卷长可自由填写（单位 mm，支持 10000、28500 等整值）。"
                                    "多页模式下作为每页长度上限；单页模式下只排满这一页，"
                                    "其余图稿列入未排清单")
        row2.addWidget(self.spin_length)
        row2.addWidget(QLabel("图间距"))
        self.spin_gap = QDoubleSpinBox()
        self.spin_gap.setRange(0.0, 20.0)
        self.spin_gap.setSingleStep(0.5)
        self.spin_gap.setDecimals(1)
        self.spin_gap.setValue(3.0)
        self.spin_gap.setSuffix(" mm")
        self.spin_gap.setFixedWidth(86)
        row2.addWidget(self.spin_gap)
        # 搜索预算与切割树优化使用程序默认值（自动搜索 + 切割树开启），
        # 不在界面展示，避免用户误操作。
        self.combo_budget = QComboBox()
        self.combo_budget.addItems(["自动搜索", "关闭", "3 秒", "5 秒", "10 秒", "20 秒", "60 秒"])
        self.combo_budget.setCurrentText("自动搜索")
        self.combo_budget.setVisible(False)
        self.chk_cpsat = QCheckBox("切割树优化")
        self.chk_cpsat.setChecked(True)
        self.chk_cpsat.setVisible(False)
        row2.addWidget(QLabel("排版模式"))
        self.combo_mode = QComboBox()
        self.combo_mode.addItems(["多页", "单页"])
        self.combo_mode.setCurrentText("多页")
        self.combo_mode.setFixedWidth(76)
        self.combo_mode.setToolTip("多页：以卷长作为每页长度，自动逐页排完全部图稿\n"
                                   "单页：只把当前这一页排满，排不下的图稿列入未排清单")
        row2.addWidget(self.combo_mode)
        row2.addWidget(QLabel("压缩"))
        self.combo_comp = QComboBox()
        self.combo_comp.addItems(["LZW 无损（推荐）", "无压缩（兼容性最好）", "ZIP 无损"])
        self.combo_comp.setFixedWidth(150)
        self.combo_comp.setToolTip("LZW/ZIP 为无损压缩，不改变图稿颜色；无压缩兼容性最好但文件最大")
        row2.addWidget(self.combo_comp)
        row2.addStretch(1)
        self.btn_reference = QPushButton("导入参考排布…")
        self.btn_reference.setMinimumWidth(112)
        self.btn_reference.setToolTip(
            "选择人工参考排布图（TIFF/PNG/JPG，按页序），自动识别每张图稿位置并生成模板；"
            "之后同尺寸图稿会自动复用该模板，只在物料更省时采用")
        self.btn_reference.setEnabled(False)
        self.btn_reference.clicked.connect(self.import_reference_layout)
        row2.addWidget(self.btn_reference)
        self.btn_start = QPushButton("开始排版")
        self.btn_start.setObjectName("primary")
        self.btn_start.setMinimumWidth(96)
        self.btn_start.clicked.connect(self.start_layout)
        self.btn_optimize = QPushButton("继续优化")
        self.btn_optimize.setToolTip("重新搜索并与历史方案比较，保留较优结果")
        self.btn_optimize.clicked.connect(lambda: self.start_layout(force_search=True))
        self.btn_optimize.hide()
        for signal in (self.combo_width.currentTextChanged, self.spin_length.valueChanged,
                       self.spin_gap.valueChanged, self.combo_mode.currentTextChanged,
                       self.chk_cpsat.toggled, self.combo_budget.currentTextChanged):
            signal.connect(self.btn_optimize.hide)
        self.btn_export = QPushButton("导出 TIFF…")
        self.btn_export.setMinimumWidth(104)
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.export_tiff)
        self.btn_new = QPushButton("新建窗口")
        self.btn_new.setMinimumWidth(82)
        self.btn_new.clicked.connect(self.open_new_window)
        row2.addWidget(self.btn_start)
        row2.addWidget(self.btn_optimize)
        row2.addWidget(self.btn_export)
        row2.addWidget(self.btn_new)
        root.addLayout(row2)

        # 批次信息条：三栏共用，保证左右标题行对齐
        self.info_label = QLabel("尚未选择批次")
        self.info_label.setWordWrap(True)
        self.info_label.setObjectName("infoLabel")
        root.addWidget(self.info_label)

        # 主体：左「图稿清单」/ 中「排版展示」/ 右「排版结果」
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.splitter = splitter

        # 左：图稿清单（含状态列）
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        list_head = QHBoxLayout()
        list_head.setContentsMargins(0, 0, 8, 0)
        list_title = QLabel("图稿清单")
        list_title.setObjectName("sectionLabel")
        list_head.addWidget(list_title)
        list_head.addStretch(1)
        self.lbl_list_summary = QLabel("共 0 张")
        self.lbl_list_summary.setObjectName("listSummaryLabel")
        list_head.addWidget(self.lbl_list_summary)
        left_layout.addLayout(list_head)

        self.art_table = QTableWidget(0, 6)
        self.art_table.setHorizontalHeaderLabels(
            ["编号", "文件名", "尺寸(mm)", "命名规格", "数量", "状态"])
        self.art_table.verticalHeader().setVisible(False)
        self.art_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.art_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.art_table.setWordWrap(False)
        self.art_table.setAlternatingRowColors(True)
        self.art_table.setShowGrid(True)
        header = self.art_table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setMinimumHeight(28)
        self.art_table.setColumnWidth(0, 44)
        self.art_table.setColumnWidth(2, 110)
        self.art_table.setColumnWidth(3, 96)
        self.art_table.setColumnWidth(4, 56)
        self.art_table.setColumnWidth(5, 100)
        self.art_table.setToolTip(
            "双击「数量」修改张数，双击「尺寸(mm)」修正排版尺寸（默认命名规格+10mm，图案按该尺寸贴满输出），"
            "双击其它列可移除整组。修改后需重新排版。")
        self.art_table.cellDoubleClicked.connect(self._on_art_double_clicked)
        left_layout.addWidget(self.art_table, 1)
        left.setMinimumWidth(300)
        left.setMaximumWidth(780)

        # 中：排版展示
        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(4)

        # 分区标题：与左右两侧「图稿清单」「排版结果」保持一致
        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 8, 0)
        self.lbl_view_title = QLabel("排版展示")
        self.lbl_view_title.setObjectName("sectionLabel")
        self.lbl_view_title.setToolTip("排版结果预览：滚轮缩放，拖动平移")
        head_row.addWidget(self.lbl_view_title)
        self.lbl_layout_stat = QLabel("")
        self.lbl_layout_stat.setObjectName("statLabel")
        self.lbl_layout_stat.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_layout_stat.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        head_row.addWidget(self.lbl_layout_stat, 1)
        center_layout.addLayout(head_row)

        # 预览卡片：与左侧清单、右侧结果使用同一种卡片边框，顶端对齐
        preview_card = QFrame()
        preview_card.setObjectName("previewCard")
        card_layout = QVBoxLayout(preview_card)
        card_layout.setContentsMargins(6, 6, 6, 6)
        card_layout.setSpacing(6)

        # 预览工具条：左侧「选区 / 导出」按钮左对齐，
        # 右侧「尾料节选 / 组合分段 / 适应窗口」靠右；变窄时右组折到下一行
        toolbar = QFrame()
        toolbar.setObjectName("previewToolbar")
        toolbar.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        toolbar_layout = ToolbarLayout(toolbar, h_spacing=6, v_spacing=6)
        toolbar_layout.setContentsMargins(8, 6, 8, 6)

        self.btn_select_printed = QPushButton('选择图稿')
        self.btn_select_printed.setObjectName('selectMode')
        self.btn_select_printed.setToolTip('选择已打印图稿：开启后在预览中拖动可一次框选多张图稿；单击可切换单张')
        self.btn_select_printed.setCheckable(True)
        self.btn_select_printed.setEnabled(False)
        self.btn_select_printed.toggled.connect(self._select_printed_mode)
        toolbar_layout.addWidget(self.btn_select_printed)
        self.btn_remove_printed = QPushButton('删除图稿（0）')
        self.btn_remove_printed.setToolTip('删除本次排版中选中的已打印图稿')
        self.btn_remove_printed.setEnabled(False)
        self.btn_remove_printed.clicked.connect(self.remove_printed)
        toolbar_layout.addWidget(self.btn_remove_printed)
        self.btn_export_sel = QPushButton('导出选中…')
        self.btn_export_sel.setToolTip(
            '只把框选的图稿导出为 TIFF，未选图稿不会写入；'
            '选中的多段图稿会按顺序合并成一张，中间未选区域被跳过，每张选中图稿均完整导出')
        self.btn_export_sel.setEnabled(False)
        self.btn_export_sel.clicked.connect(self.export_selected_group)
        toolbar_layout.addWidget(self.btn_export_sel)
        self.btn_export_rest = QPushButton('导出剩余…')
        self.btn_export_rest.setToolTip(
            '把未选中的图稿按顺序合并成一张连续 TIFF（跨页也按页序拼接），'
            '打印到新的一整卷布上；已选图稿不会写入')
        self.btn_export_rest.setEnabled(False)
        self.btn_export_rest.clicked.connect(self.export_remaining_artworks)
        toolbar_layout.addWidget(self.btn_export_rest)
        self.btn_leftover = QPushButton("尾料节选…")
        self.btn_leftover.setToolTip(
            "勾选任意组合（可不连续），按所选总长合并成一张 TIFF，"
            "用来打印到卷尾或其他批次剩余的尾料上")
        self.btn_leftover.setEnabled(False)
        self.btn_leftover.clicked.connect(self.open_leftover_dialog)
        toolbar_layout.add_right(self.btn_leftover)
        self.chk_combos = QPushButton("组合分段")
        self.chk_combos.setObjectName("toolToggle")
        self.chk_combos.setToolTip(
            "在预览中显示可整幅横切的组合分界线和每个组合的用布长度；"
            "组合之间可以裁开，单独打印")
        self.chk_combos.setCheckable(True)
        self.chk_combos.setEnabled(False)
        self.chk_combos.toggled.connect(self._toggle_combinations)
        toolbar_layout.add_right(self.chk_combos)
        self.btn_fit = QPushButton("适应窗口")
        self.btn_fit.setToolTip("按实际用布长度适应视图（卷尾未用空白不计入）")
        self.btn_fit.clicked.connect(self._fit_preview)
        toolbar_layout.add_right(self.btn_fit)

        card_layout.addWidget(toolbar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.canvas = PreviewCanvas()
        self.canvas.selectionChanged.connect(self._printed_selection_changed)
        self.scroll.setWidget(self.canvas)
        # 框选模式提示条固定在滚动视口左上角。画在画布内容里会随内容滚动，
        # 并在局部重绘时被反复写进画布，留下红色重影。
        self.select_hint = QLabel(self.scroll.viewport())
        self.select_hint.setObjectName("selectHint")
        self.select_hint.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.select_hint.move(10, 10)
        self.select_hint.hide()
        card_layout.addWidget(self.scroll, 1)
        center_layout.addWidget(preview_card, 1)
        center.setMinimumWidth(420)

        # 右：排版结果（汇总、每页情况、未排入清单与告警）
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        result_head = QHBoxLayout()
        result_head.setContentsMargins(0, 0, 0, 0)
        result_title = QLabel("排版结果")
        result_title.setObjectName("sectionLabel")
        result_head.addWidget(result_title)
        result_head.addStretch(1)
        self.lbl_report_summary = QLabel("")
        self.lbl_report_summary.setObjectName("listSummaryLabel")
        result_head.addWidget(self.lbl_report_summary)
        right_layout.addLayout(result_head)
        self.report_view = QTextBrowser()
        self.report_view.setOpenExternalLinks(False)
        self.report_view.setFrameShape(QFrame.NoFrame)
        right_layout.addWidget(self.report_view, 1)
        right.setMinimumWidth(260)
        right.setMaximumWidth(780)

        splitter.addWidget(left)
        splitter.addWidget(center)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([700, 880, 350])
        root.addWidget(splitter, 1)

        # 底部
        bottom = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setFixedHeight(18)
        self.progress.setVisible(False)
        self.lbl_status = QLabel("就绪：尺寸按 像素 ÷ 150dpi × 25.4 计算 mm（含出血）")
        self.lbl_status.setObjectName("statusLabel")
        bottom.addWidget(self.lbl_status, 1)
        self.btn_cancel = QPushButton("取消导出")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._cancel_export)
        bottom.addWidget(self.btn_cancel)
        # 只在排版进行中显示：手动结束自动搜索，立即采用已找到的最佳方案。
        self.btn_stop_layout = QPushButton("停止并采用最优")
        self.btn_stop_layout.setToolTip("结束当前自动搜索，立即采用已找到的最佳方案")
        self.btn_stop_layout.setVisible(False)
        self.btn_stop_layout.clicked.connect(self.stop_layout)
        bottom.addWidget(self.btn_stop_layout)
        bottom.addWidget(self.progress)
        root.addLayout(bottom)

    def _apply_style(self):
        self.setStyleSheet("""
        QMainWindow { background: #f4f6f9; }
        QLabel { color: #263244; }
        QLabel#infoLabel { background:#ffffff; border:1px solid #e0e5ec; border-radius:6px;
                           padding:8px 10px; font-size:10pt; }
        QLabel#statLabel { color:#2563eb; font-weight:bold; }
        QLabel#statusLabel { color:#5b6676; }
        QLabel#sectionLabel { color:#263244; font-weight:bold; font-size:10pt; }
        QLabel#listSummaryLabel { color:#5b6676; }
        QTableWidget { background:#ffffff; border:1px solid #e0e5ec; border-radius:6px;
                       gridline-color:#edf1f6; alternate-background-color:#f7f9fc;
                       selection-background-color:#dbe8fb; selection-color:#1f2b3d; }
        QTableWidget::item { padding:3px 6px; }
        QHeaderView::section { background:#f2f4f7; color:#4a5566; border:none;
                               border-bottom:1px solid #dfe4ec; padding:5px 6px; font-weight:bold; }
        QTextBrowser { background:#ffffff; border:1px solid #e0e5ec; border-radius:6px; padding:6px 8px; }
        QFrame#previewCard { background:#ffffff; border:1px solid #e0e5ec; border-radius:6px; }
        QFrame#previewToolbar { background:#f7f9fc; border:1px solid #e8edf5; border-radius:6px; }
        QFrame#previewToolbar QPushButton { padding:4px 12px; min-height:22px; }
        QFrame#previewToolbar QPushButton#toolToggle:checked { background:#e8f0fe;
                                                              border-color:#9bb8e4; color:#1d4ed8;
                                                              font-weight:bold; }
        QFrame#previewToolbar QPushButton#toolToggle:checked:hover { background:#dbe8fb; }
        QLineEdit { background:#ffffff; border:1px solid #cfd6e0; border-radius:4px; padding:5px 8px; }
        QComboBox, QDoubleSpinBox { background:#ffffff; border:1px solid #cfd6e0; border-radius:4px;
                                    padding:3px 6px; min-height:22px; }
        QPushButton { background:#ffffff; border:1px solid #c7cfdb; border-radius:4px;
                      padding:5px 14px; min-height:22px; }
        QPushButton:hover { background:#edf3fc; border-color:#9bb8e4; }
        QPushButton:disabled { color:#a0a8b4; background:#f4f5f7; border-color:#e0e3e8; }
        QPushButton#primary { background:#2563eb; color:#ffffff; border:1px solid #2563eb;
                              font-weight:bold; }
        QPushButton#primary:hover { background:#1d4ed8; }
        QPushButton#primary:disabled { background:#a9c1f2; border-color:#a9c1f2; color:#ffffff; }
        QPushButton#selectMode:checked { background:#dc2626; color:#ffffff; border:1px solid #dc2626;
                                         font-weight:bold; }
        QPushButton#selectMode:checked:hover { background:#b91c1c; border-color:#b91c1c; }
        QLabel#selectHint { background:#dc2626; color:#ffffff; border-radius:5px;
                            padding:5px 12px; font-size:8.5pt; }
        QScrollArea { background:#ffffff; border:1px solid #e0e5ec; border-radius:6px; }
        QProgressBar { border:1px solid #d6dce5; border-radius:3px; background:#ffffff;
                       text-align:center; font-size:8pt; }
        QProgressBar::chunk { background:#2563eb; border-radius:2px; }
        QSplitter::handle { background:#e6eaf0; width:5px; }
        """)

    # ---------------- 批次 ----------------
    def _selection_dir(self, key: str) -> str:
        settings = QSettings("AutoLayoutTool", "图稿自动智能排版")
        # 首次使用某个入口时，优先沿用另一个入口的有效目录。
        other = "artwork_dir" if key == "batch_dir" else "batch_dir"
        for name in (key, other):
            saved = settings.value(name, "", type=str)
            if not saved:
                continue
            directory = Path(saved)
            # 保留实际批次路径，选择下一批时从同级批次列表打开。
            if key == name == "batch_dir":
                directory = directory.parent
            if directory.is_dir():
                return str(directory)
        return str(Path.home())

    def _remember_selection_dir(self, key: str, directory: Path):
        self._last_dir = str(directory)
        settings = QSettings("AutoLayoutTool", "图稿自动智能排版")
        settings.setValue(key, self._last_dir)
        settings.sync()

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择批次文件夹", self._selection_dir("batch_dir"),
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if folder:
            self.load_folder(folder)

    def choose_folder_with_preview(self):
        dialog = BatchFolderDialog(self, self._selection_dir("batch_dir"))
        if dialog.exec_() and dialog.selectedFiles():
            self.load_folder(dialog.selectedFiles()[0])
        dialog.deleteLater()

    def load_folder(self, folder: str):
        try:
            scan = scan_folder(Path(folder))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "读取失败", str(exc))
            return
        if scan.items:
            self._remember_selection_dir("batch_dir", scan.folder)
        self._load_scan(scan, str(scan.folder))

    def choose_files(self):
        """手动挑选一个或几个图稿文件（Ctrl+A 可全选当前文件夹内的图稿）。"""
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择图稿文件（可多选，Ctrl+A 全选）", self._selection_dir("artwork_dir"),
            "图稿文件 (*.jpg *.jpeg *.png);;所有文件 (*.*)")
        if not files:
            return
        picked = [Path(f) for f in files]
        valid = [p for p in picked if p.suffix.lower() in SUPPORTED_EXTS]
        skipped = len(picked) - len(valid)
        if not valid:
            QMessageBox.warning(self, "无法排版",
                                "所选文件中没有 JPG/PNG 图稿，请重新选择。")
            return
        current = self.scan_result
        originals = current.items if current else []
        unique: List[Path] = []
        seen = {item.path.resolve() for item in originals}
        for path in valid:
            key = path.resolve()
            if key not in seen:
                seen.add(key)
                unique.append(key)
        if not unique:
            self.lbl_status.setText("所选图稿已在当前批次中，双击清单中的「数量」可修改张数。")
            return
        unique.sort(key=lambda p: natural_key(p.name))
        scan = scan_files(unique, label="手动选择", source="来自手动选择")
        if skipped:
            scan.warnings.append("已忽略 %d 个非 JPG/PNG 文件。" % skipped)
        if not scan.items:
            QMessageBox.warning(self, "读取失败",
                                "\n".join(scan.warnings[:5]))
            return
        dialog = ArtworkQuantityDialog(scan.items, self)
        if dialog.exec_() != QDialog.Accepted:
            return
        self._remember_selection_dir("artwork_dir", scan.items[0].path.parent)
        ignored = len(files) - len(scan.items)
        first = max((item.index for item in originals), default=0) + 1
        copies = []
        for item, qty in zip(scan.items, dialog.quantities):
            copies.extend(self._expand_clones(item, qty, first + len(copies)))
        added = len(copies)
        scan.items = copies
        scan.folder_note = f"手动选择 {added} 张，跳过 {ignored} 个文件"
        if originals:
            total = len(originals) + added
            scan = ScanResult(current.folder, originals + scan.items, None,
                              f"原有 {len(originals)} 张，追加 {added} 张，共 {total} 张",
                              current.warnings + scan.warnings)
            self._load_scan(scan, f"{current.folder}（含追加图稿，共 {total} 张）", append=True)
            note = f"，跳过 {ignored} 个重复或无效文件" if ignored else ""
            self.lbl_status.setText(f"已追加 {added} 张{note}，共 {total} 张，点击「开始排版」一起重排")
            return
        dirs = {p.parent for p in unique}
        if len(dirs) == 1:
            label = "%s（手动选择 %d 张）" % (next(iter(dirs)), len(scan.items))
        else:
            label = "手动选择 %d 张（来自 %d 个文件夹）" % (len(scan.items), len(dirs))
        self._load_scan(scan, label)

    def _load_scan(self, scan: ScanResult, path_label: str, *, append=False):
        self.btn_optimize.hide()
        if append:
            self._collect_fillers()
        else:
            self._pending_fillers = []
            self._fillers_use_tail = False
        self.scan_result = scan
        self.layout_result = None
        self.export_result = None
        self.canvas.set_layout(None)
        self.btn_select_printed.setChecked(False)
        self.btn_select_printed.setEnabled(False)
        self.btn_export.setEnabled(False)
        self.chk_combos.setChecked(False)
        self.chk_combos.setEnabled(False)
        self.btn_leftover.setEnabled(False)
        self.canvas.set_highlight(None)
        self.btn_fill.setEnabled(False)
        self.btn_remove_fill.setEnabled(False)
        self.btn_reference.setEnabled(True)
        self.lbl_layout_stat.setText("")
        self.edit_path.setText(path_label)
        self.setWindowTitle("图稿自动智能排版 v%s - %s" % (__version__, scan.folder.name))
        self.progress.setVisible(False)
        self.progress.setValue(0)
        self.lbl_status.setText("已读取 %d 个图稿，点击「开始排版」" % len(scan.items))
        self.info_label.setText(self._info_text(scan))
        self._populate_art_table(None)
        self.lbl_report_summary.setText("待排版")
        self._show_report_placeholder()

    def _info_text(self, scan: ScanResult) -> str:
        mismatch = len([i for i in scan.items if i.mismatch])
        parts = ["<b>批次：</b>%s" % scan.folder.name,
                 "<b>图稿：</b>%d 张" % len(scan.items)]
        if scan.expected_count is not None:
            parts.append("<b>标注：</b>%d 张" % scan.expected_count)
        if mismatch:
            parts.append("<span style='color:#c0392b'><b>尺寸异常：</b>%d 张</span>" % mismatch)
        return "　".join(parts)

    def _populate_art_table(self, layout: Optional[LayoutResult] = None):
        """普通图稿和补图分别按文件汇总，保留每张的排版编号。"""
        scan = self.scan_result
        originals = list(scan.items) if scan is not None else []
        packed_counter: Counter = Counter()
        filler_groups: "OrderedDict" = OrderedDict()
        if layout is not None:
            packed_counter = Counter(p.item.index for r in layout.rolls for p in r.placements)
            fillers = sorted((i for i in layout.items if i.index in layout.filler_indices),
                             key=lambda i: i.index)
            for it in fillers:
                key = (str(it.path.resolve()), round(it.actual_w_cm, 2),
                       round(it.actual_h_cm, 2))
                filler_groups.setdefault(key, []).append(it)

        original_groups = {}
        for item in originals:
            original_groups.setdefault(item.path, []).append(item)
        rows = []
        for is_filler, groups in ((False, original_groups), (True, filler_groups)):
            for group in groups.values():
                first = group[0]
                indices = [i.index for i in group]
                label = str(first.index)
                if len(indices) > 1:
                    label += f"~{indices[-1]}" if indices[-1] - first.index == len(indices) - 1 else "…"
                rows.append((label, indices, first.path, first.filename,
                             "%.1f×%.1f" % (first.actual_w_cm * 10, first.actual_h_cm * 10),
                             first.named_text, len(group), is_filler, first.excluded,
                             first.mismatch, first.mismatch_detail,
                             first.size_override, first.pixel_text))

        table = self.art_table
        table.setRowCount(len(rows))
        packed_n = unplaced_n = excluded_n = filler_packed_n = filler_total_n = 0
        for row, (label, indices, path, filename, size_text, named_text,
                  qty, is_filler, excluded, mismatch, mismatch_detail,
                  size_override, pixel_text) in enumerate(rows):
            if layout is None:
                status, color = "未排", "#7a8595"
            elif is_filler:
                placed = sum(packed_counter.get(idx, 0) for idx in indices)
                filler_total_n += qty
                filler_packed_n += placed
                if placed <= 0:
                    status, color = "补图·未排入", "#c0392b"
                elif placed < qty:
                    status, color = "补图·已排入 %d/%d" % (placed, qty), "#b26a00"
                else:
                    status, color = "补图·已排入", "#1e7d32"
            elif excluded:
                status, color = "已排除", "#7a8595"
                excluded_n += qty
            else:
                placed = sum(packed_counter[idx] for idx in indices)
                packed_n += placed
                unplaced_n += qty - placed
                if placed == qty:
                    status, color = "已排入", "#1e7d32"
                elif placed:
                    status, color = f"已排 {placed}/{qty}", "#b26a00"
                else:
                    status, color = "未排入", "#c0392b"
            values = [label, filename, size_text, named_text, str(qty), status]
            for col, val in enumerate(values):
                cell = QTableWidgetItem(val)
                if col == 0:
                    cell.setData(Qt.UserRole, indices[0])
                    cell.setData(Qt.UserRole + 1, is_filler)
                    cell.setData(Qt.UserRole + 2, indices)
                    cell.setToolTip("编号：" + "、".join(map(str, indices)))
                if col == 4:
                    cell.setToolTip("双击修改数量（1～999 张）")
                if col == 1:
                    cell.setToolTip(str(path))
                if col == 2:
                    if size_override:
                        cell.setText(size_text + " ✎")
                        cell.setToolTip(
                            "已手动修正排版尺寸（原实际像素尺寸 %s，按文件 DPI 换算）\n"
                            "导出时图稿按该尺寸贴满输出，图案尺寸与排版尺寸一致" % pixel_text)
                        cell.setForeground(QColor("#2563eb"))
                    else:
                        cell.setToolTip("实际像素尺寸（按文件 DPI，未写入时按 150dpi）" +
                                        ("　·　尺寸异常，已按实际尺寸排入" if mismatch else "")
                                        + "\n双击可修正为正确的排版尺寸")
                if col == 3:
                    # 尺寸异常（命名规格与实际像素尺寸偏差超限）单独标红提示，仍按实际尺寸排入
                    cell.setText(named_text + " ⚠" if mismatch else named_text)
                    cell.setToolTip(mismatch_detail if mismatch else named_text)
                    if mismatch:
                        cell.setForeground(QColor("#c0392b"))
                if col in (0, 2, 3, 4, 5):
                    cell.setTextAlignment(Qt.AlignCenter)
                if col == 5:
                    cell.setForeground(QColor(color))
                table.setItem(row, col, cell)
        # 命名规格列按内容自适应，避免「65.5×62」等规格被截断显示为省略号
        table.resizeColumnToContents(3)
        if table.columnWidth(3) < 96:
            table.setColumnWidth(3, 96)
        if layout is None:
            self.lbl_list_summary.setText("共 %d 张 · 待排版" % len(originals))
        else:
            summary = "共 %d 张 · 已排 %d · 未排 %d" % (len(originals), packed_n, unplaced_n)
            if excluded_n:
                summary += " · 已排除 %d" % excluded_n
            if filler_total_n:
                summary += " · 补图 %d（已排 %d）" % (filler_total_n, filler_packed_n)
            self.lbl_list_summary.setText(summary)

    @staticmethod
    def _expand_clones(template: ImageItem, count: int, start_index: int) -> List[ImageItem]:
        """把一个图稿模板复制成 count 张，每张分配连续独立编号。"""
        return [replace(template, index=start_index + k) for k in range(count)]

    def _edit_filler_quantity(self, group: List[ImageItem]) -> None:
        """双击数量列：调整某组补图的张数（移除旧副本后按新数量重新补入）。"""
        layout = self.layout_result
        if layout is None or not group:
            return
        template = group[0]
        old_count = len(group)
        new_qty, ok = QInputDialog.getInt(
            self, "补图数量", "「%s」要排入多少张（1~999）？" % template.filename,
            old_count, 1, 999)
        if not ok or new_qty == old_count:
            return
        res = remove_fillers(layout, [i.index for i in group])
        next_index = max((i.index for i in res.items), default=0) + 1
        clones = self._expand_clones(template, new_qty, next_index)
        clone_ids = {c.index for c in clones}
        res = add_fillers(res, clones, allow_tail=self._fillers_use_tail)
        self._layout_done(res, post_checks=False)
        placed = sum(1 for r in res.rolls for p in r.placements if p.item.index in clone_ids)
        self.lbl_status.setText(
            "已将补图「%s」数量调整为 %d 张，成功排入 %d 张；原图位置与用布长度不变"
            % (template.filename, new_qty, placed))

    def _edit_art_size(self, item: ImageItem, indices: List[int]) -> None:
        """双击「尺寸(mm)」列：把该文件所有副本的排版尺寸修正为正确尺寸。

        只改排版的占位尺寸（默认命名为+10mm 出血），不改动图稿像素与颜色；导出/预览
        按该尺寸把图稿贴满输出，图案尺寸与排版尺寸一致。
        """
        scan = self.scan_result
        if scan is None:
            return
        dlg = ArtworkSizeDialog(item, self)
        if dlg.exec_() != QDialog.Accepted:
            return
        w_cm, h_cm = dlg.size_cm
        group = set(indices)
        items = []
        for it in scan.items:
            if it.index in group:
                it = replace(it, actual_w_cm=w_cm, actual_h_cm=h_cm,
                             size_override=dlg.override)
                validate_item(it)
            items.append(it)
        size_text = "%.1f×%.1f mm" % (w_cm * 10, h_cm * 10)
        if dlg.override:
            note = "「%s」尺寸已修正为 %s（共 %d 张）" % (item.filename, size_text, len(indices))
        else:
            note = "「%s」尺寸已恢复为实际像素尺寸 %s（共 %d 张）" % (
                item.filename, size_text, len(indices))
        updated = ScanResult(scan.folder, items, scan.expected_count, note,
                             list(scan.warnings))
        self._load_scan(updated, "%s（共 %d 张）" % (scan.folder, len(items)), append=True)
        # 待补图里同一文件的副本同步修正，避免同一文件在清单中出现两种尺寸
        self._pending_fillers = [
            replace(f, actual_w_cm=w_cm, actual_h_cm=h_cm, size_override=dlg.override)
            if f.path == item.path else f
            for f in self._pending_fillers]
        self.lbl_status.setText(note + "，点击「开始排版」按新尺寸重新排版")

    def _on_art_double_clicked(self, row: int, col: int):
        """双击数量修改张数，双击尺寸修正排版尺寸，双击其它列确认移除整组。"""
        if not self.btn_choose_files.isEnabled():
            return
        cell = self.art_table.item(row, 0)
        if cell is None:
            return
        index = cell.data(Qt.UserRole)
        if index is None:
            return
        indices = cell.data(Qt.UserRole + 2) or [index]
        is_filler = bool(cell.data(Qt.UserRole + 1))
        layout = self.layout_result

        if is_filler:
            if layout is None:
                return
            group = [i for i in layout.items if i.index in set(indices)]
            if not group:
                return
            if col == 4:  # 数量列
                self._edit_filler_quantity(group)
                return
            if col == 2:  # 尺寸列
                self.lbl_status.setText(
                    "补图不支持直接修改尺寸：请先删除该组补图，修正尺寸后再重新补入。")
                return
            if QMessageBox.question(
                    self, "删除补图",
                    "从当前排版中删除补图「%s」共 %d 张？\n"
                    "只移除该组补图，原图位置与用布长度不变。"
                    % (group[0].filename, len(group)),
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            result = remove_fillers(layout, indices)
            self._layout_done(result, post_checks=False)
            self.lbl_status.setText(
                "已删除补图「%s」%d 张；原图位置与用布长度不变"
                % (group[0].filename, len(group)))
            return

        scan = self.scan_result
        if scan is None:
            return
        item = next((i for i in scan.items if i.index == index), None)
        if item is None:
            return
        if col == 2:  # 尺寸列：修正排版尺寸
            self._edit_art_size(item, indices)
            return
        if col == 4:
            qty, ok = QInputDialog.getInt(
                self, "图稿数量", f"「{item.filename}」共排多少张？修改后需重新排版。",
                len(indices), 1, 999)
            if not ok or qty == len(indices):
                return
            note = f"「{item.filename}」已调整为 {qty} 张"
        else:
            if QMessageBox.question(
                    self, "移除图稿",
                    f"从当前批次移除「{item.filename}」共 {len(indices)} 张？\n"
                    "原文件不会删除，移除后需要重新排版。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            qty = 0
            note = f"已移除「{item.filename}」共 {len(indices)} 张"

        # 保留其它图稿的编号，新增副本沿用批次最大编号往后分配。
        removed = set(indices[qty:])
        items = [i for i in scan.items if i.index not in removed]
        if qty > len(indices):
            first = max(i.index for i in items) + 1
            items.extend(self._expand_clones(item, qty - len(indices), first))
        updated = ScanResult(scan.folder, items, None, note, list(scan.warnings))
        self._load_scan(updated, f"{scan.folder}（共 {len(items)} 张）", append=True)
        self.lbl_status.setText(f"{note}，批次共 {len(items)} 张，点击「开始排版」重新排版")

    def _show_report_placeholder(self):
        self._set_report_html(
            "<html><body style='font-family:Microsoft YaHei UI;font-size:9.5pt;color:#5b6676;'>"
            "<p>完成排版后，这里会显示汇总、每页情况、未排入清单与告警。</p>"
            "<p>左侧图稿清单的「状态」列会同步标记每张图稿是否已排入。</p>"
            "</body></html>")

    def _set_report_html(self, html: str):
        """更新右侧排版结果，并回到左上角（避免表格过宽时停在右侧）。"""
        self.report_view.setHtml(html)
        self.report_view.verticalScrollBar().setValue(0)
        self.report_view.horizontalScrollBar().setValue(0)


    # ---------------- 参考排布 → 模板 ----------------
    def import_reference_layout(self):
        if self.scan_result is None:
            QMessageBox.information(self, "提示", "请先选择批次文件夹或图稿文件。")
            return
        if self.reference_worker is not None and self.reference_worker.isRunning():
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择人工参考排布图（按页序）", self._last_dir,
            "参考排布图 (*.tif *.tiff *.png *.jpg *.jpeg);;所有文件 (*.*)")
        if not files:
            return
        self._last_dir = str(Path(files[0]).parent)
        width = _parse_width_cm(self.combo_width.currentText())
        length = self.spin_length.value() / 10.0
        gap = self.spin_gap.value() / 10.0
        self._set_busy(True, "正在识别参考排布…")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.reference_worker = ReferenceImportWorker(
            self.scan_result, files, width, length, gap)
        self.reference_worker.progress.connect(self.lbl_status.setText)
        self.reference_worker.done.connect(self._on_reference_done)
        self.reference_worker.failed.connect(self._on_reference_failed)
        self.reference_worker.start()

    def _finish_reference(self):
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)

    def _reference_stopped(self) -> bool:
        return (self.reference_worker is not None
                and self.reference_worker.stop_event.is_set())

    def _on_reference_done(self, result):
        self._finish_reference()
        if self._reference_stopped():
            self.lbl_status.setText("已取消参考图识别")
            return
        from .layout_templates import template_dirs

        folder = getattr(getattr(self.scan_result, "folder", None), "name", "") or "手动选择"
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", folder).strip("_") or "手动选择"
        target_dir = template_dirs()[-1]
        # 文件名带上模板几何内容的短哈希：不同批次文件夹同名时不会互相覆盖。
        geometry = {k: v for k, v in result.template.items() if k not in ("name", "note")}
        digest = hashlib.sha1(
            json.dumps(geometry, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:10]
        template_name = "%s_%s_reference" % (safe, digest)
        template = dict(result.template, name=template_name)
        target = target_dir / ("%s.json" % template_name)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(template, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", "模板已生成，但保存失败：%s" % exc)
            return
        low = ""
        if result.low_scores:
            low = "\n匹配度较低的图稿：%s" % "、".join(
                "%s（%.0f%%）" % (name[:24], score * 100)
                for name, score in result.low_scores[:3])
        self.lbl_status.setText("参考模板已生成，排版时会自动复用")
        QMessageBox.information(
            self, "参考模板已生成",
            "已识别 %d 张图稿，生成 %d 页模板，参考利用率 %.2f%%（用布 %.0f cm）。%s\n\n"
            "模板已保存到：\n%s\n\n下次对同尺寸图稿排版时会自动套用，"
            "且仅在物料更省时采用。"
            % (result.matched, result.page_count, result.utilization,
               result.material_cm, low, target))

    def _on_reference_failed(self, message: str):
        self._finish_reference()
        if self._reference_stopped():
            self.lbl_status.setText("已取消参考图识别")
            return
        self.lbl_status.setText("参考模板生成失败")
        QMessageBox.critical(self, "参考模板生成失败", message)

    # ---------------- 排版 ----------------
    def _collect_fillers(self):
        if self.layout_result is not None:
            filler_ids = set(self.layout_result.filler_indices)
            self._pending_fillers = [i for i in self.layout_result.items
                                     if i.index in filler_ids]

    def start_layout(self, *, force_search: bool = False):
        if self.layout_worker is not None and self.layout_worker.isRunning():
            return
        if self.scan_result is None:
            QMessageBox.information(self, "提示", "请先选择批次文件夹或图稿文件。")
            return
        if not self.scan_result.items:
            QMessageBox.information(self, "提示", "当前批次没有剩余图稿，请重新选择图稿。")
            return
        mismatches = self.scan_result.mismatch_items
        if mismatches:
            dlg = MismatchDialog(mismatches, self)
            if dlg.exec_() != QDialog.Accepted or dlg.mode is None:
                return
            apply_exclusion(self.scan_result, dlg.mode == MismatchDialog.MODE_EXCLUDE)
        else:
            apply_exclusion(self.scan_result, False)

        self._layout_started_at = monotonic()
        self.btn_optimize.hide()
        self.lbl_layout_stat.clear()
        # 重新排版时保留已上传的补图，排版完成后自动重新插入（补图只填空档，不参与重排）。
        self._collect_fillers()

        width = _parse_width_cm(self.combo_width.currentText())
        length = self.spin_length.value() / 10.0
        gap = self.spin_gap.value() / 10.0
        budget_text = self.combo_budget.currentText()
        continuous = budget_text == "自动搜索"
        budget = 0.0 if budget_text == "关闭" else (3.0 if continuous else float(budget_text.split()[0]))

        # 图序由 ParallelLayoutWorker 决定（parallel_pack.ORDERS 中的多种排序并行比选）。
        self._set_busy(True, "正在排版…")
        self._populate_art_table(None)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        page_mode = self.combo_mode.currentText() == "多页"
        # 搜索、预览校验和历史比选使用同一批可排图稿。保留原编号和用户排除项。
        scan = self.scan_result
        self._oversized = [i for i in scan.items if not i.excluded and not i.fits_sheet(width, length)]
        if self._oversized:
            blocked = {i.index for i in self._oversized}
            scan = replace(scan, items=[i for i in scan.items if i.index not in blocked])
            numbers = "、".join(f"#{i.index}" for i in self._oversized[:4])
            if len(blocked) > 4:
                numbers += "等"
            self.lbl_layout_stat.setText(f"{numbers} 共 {len(blocked)} 张尺寸超限，已跳过")
            if not any(not i.excluded for i in scan.items):
                self._pending_fillers = []
                self._on_layout_worker_done(LayoutResult(
                    folder=scan.folder, items=scan.items, rolls=[], unplaced=[],
                    excluded=scan.items, suggestions=[], expected_count=scan.expected_count,
                    roll_width_cm=width, roll_length_cm=length, gap_cm=gap,
                    page_mode=page_mode, single_roll=not page_mode))
                self.lbl_status.setText("所有待排图稿均超出卷面，请调整卷宽或卷长后重新排版。")
                return
        if continuous:
            # 自动搜索：进程级并行跑多种图序，墙钟≈单次，取较优者。
            self.layout_worker = ParallelLayoutWorker(
                scan, width, length, gap,
                single_roll=not page_mode, page_mode=page_mode,
                cpsat_cutting=self.chk_cpsat.isChecked(),
                force_search=force_search or bool(self._oversized),
                started_at=self._layout_started_at)
        else:
            self.layout_worker = LayoutWorker(scan, width, length, gap, budget,
                                              single_roll=not page_mode, continuous=continuous,
                                              page_mode=page_mode,
                                              cpsat_cutting=self.chk_cpsat.isChecked())
        self.layout_worker.progress.connect(self.lbl_status.setText)
        self.btn_stop_layout.setVisible(True)
        self.btn_stop_layout.setEnabled(True)
        if continuous:
            self.layout_worker.preview.connect(self._show_layout_preview)
        self.layout_worker.done.connect(self._on_layout_worker_done)
        self.layout_worker.failed.connect(self._layout_failed)
        self.layout_worker.start()

    def _show_layout_preview(self, layout: LayoutResult):
        """搜索期间仅更新预览，导出仍等待最终结果。"""
        _diag_log("preview update rolls=%d packed=%d"
                  % (len(layout.rolls), layout.packed_count))
        self.canvas.set_layout(layout)
        _diag_log("preview set_layout returned")
        self.lbl_report_summary.setText(
            '当前可用方案：%d 页/卷，%d 张；正在继续优化' % (len(layout.rolls), layout.packed_count))

    def stop_layout(self):
        """手动早停：结束当前自动搜索，采用已找到的最佳方案。"""
        worker = self.layout_worker
        if worker is not None and worker.isRunning():
            worker.stop_event.set()
            self.btn_stop_layout.setEnabled(False)
            self.lbl_status.setText('正在采用当前最优方案…')

    def _on_layout_worker_done(self, layout: LayoutResult):
        """排版线程完成后，把之前上传的补图重新填回卷内空档。"""
        _diag_log("worker done received packed=%d" % layout.packed_count)
        if self._oversized:
            # 在补图分配编号前恢复完整清单，避免同号或丢失超限图稿。
            warnings = [f"#{i.index} {i.filename}（{i.actual_text}）旋转后仍超出卷面，未排入"
                        for i in self._oversized]
            layout = replace(layout, items=list(self.scan_result.items),
                             unplaced=layout.unplaced + self._oversized,
                             warnings=layout.warnings + warnings)
            self._oversized = []
        fillers = self._pending_fillers
        self._pending_fillers = []
        if not fillers:
            self._layout_done(layout)
        else:
            next_index = max((i.index for i in layout.items), default=0) + 1
            for offset, item in enumerate(fillers):
                item.index = next_index + offset
            result = add_fillers(layout, fillers, allow_tail=self._fillers_use_tail)
            self._layout_done(result)
            self.lbl_status.setText(
                "排版完成，已重新插入补图 %d/%d 张（卷内空档优先，原图位置未变）"
                % (result.filler_packed_count, len(fillers)))
        if getattr(self.sender(), "reused_history", False):
            self.btn_optimize.show()
            self.lbl_status.setText(self.lbl_status.text().replace("排版完成", "已复用历史方案", 1))

    def _layout_done(self, layout: LayoutResult, post_checks: bool = True):
        self.btn_stop_layout.setVisible(False)
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.layout_result = layout
        self.export_result = None
        _diag_log("_layout_done set_layout start")
        self.canvas.set_layout(layout)
        _diag_log("_layout_done set_layout returned")
        self.btn_select_printed.setChecked(False)
        self.btn_select_printed.setEnabled(bool(layout.packed_count))
        self.btn_export.setEnabled(bool(layout.packed_count))
        self.chk_combos.setEnabled(bool(layout.packed_count))
        self.btn_leftover.setEnabled(bool(layout.packed_count))
        self.btn_fill.setEnabled(_can_upload_fillers(layout))
        self.btn_remove_fill.setEnabled(bool(layout.filler_indices))
        try:
            self._set_report_html(build_report_html(layout, self.scan_result))
        except Exception:
            import html as _html
            err = traceback.format_exc()
            self._set_report_html(
                "<h3 style='color:#c0392b'>排版结果生成出错</h3>"
                "<pre style='font-size:8pt;color:#c0392b;white-space:pre-wrap;'>%s</pre>"
                % _html.escape(err))
        self._populate_art_table(layout)
        unit = "页" if layout.page_mode else "卷"
        if layout.page_mode and len(layout.rolls) > 1:
            # 多页模式：分别显示每页利用率
            utils_txt = "、".join("第%d页 %.1f%%" % (r.index, r.utilization_used * 100)
                                  for r in layout.rolls[:4])
            if len(layout.rolls) > 4:
                utils_txt += "…"
            self.lbl_report_summary.setText(
                "共 %d 页 · 未排 %d 张 · %s"
                % (len(layout.rolls), len(layout.unplaced), utils_txt))
        else:
            self.lbl_report_summary.setText(
                "共 %d %s · 未排 %d 张 · 利用率 %.1f%%"
                % (len(layout.rolls), unit, len(layout.unplaced),
                   layout.overall_utilization * 100))
        # 只在本次排版完成时结算，后续手动增删补图沿用原耗时。
        if self._layout_started_at is not None:
            layout.elapsed_sec = monotonic() - self._layout_started_at
            self._layout_started_at = None
        total_util = layout.overall_utilization * 100
        if layout.page_mode:
            summary = f"共 {len(layout.rolls)} 页"
        elif layout.single_roll:
            summary = f"单页模式　本页 {layout.packed_count} 张　用布 {layout.total_used_length_cm * 10:.1f} mm"
        else:
            summary = f"共 {len(layout.rolls)} 卷　实际用布 {layout.total_used_length_cm * 10:.1f} mm"
        self.lbl_layout_stat.setText(f"{summary}　利用率 {total_util:.1f}%　{_fmt_elapsed(layout.elapsed_sec)}")
        if layout.page_mode:
            self.lbl_status.setText("排版完成：共 %d 页，%d 张已排入，%d 张未排入（可直接导出 TIFF，每页一个文件）"
                                    % (len(layout.rolls), layout.packed_count, len(layout.unplaced)))
        else:
            self.lbl_status.setText("排版完成：%d 张已排入，%d 张未排入"
                                    % (layout.packed_count, len(layout.unplaced)))
        self._update_info_after_layout(layout)
        if post_checks and layout.packed_count:
            self._post_layout_checks(layout)

    def _update_info_after_layout(self, layout: LayoutResult):
        bound = ""
        if layout.rolls:
            interior_ratio = (layout.interior_free_area_cm2 /
                              max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
            bound = ("　<b>卷内空档：</b>%.2f㎡（%.1f%%）　<b>卷尾剩余：</b>%.0f mm"
                     % (layout.interior_free_area_cm2 / 10000.0, interior_ratio * 100,
                        layout.tail_available_cm * 10.0))
        if layout.page_mode:
            # 每页利用率与未排数量已在右侧「排版结果」面板展示，顶部只显示整体利用率
            self.info_label.setText("%s　<b>页数：</b>%d　<b>已排：</b>%d 张　<b>利用率：</b>%s"
                                    % (self._info_text(self.scan_result), len(layout.rolls),
                                       layout.packed_count,
                                       _fmt_util(layout.overall_utilization)))
            return
        self.info_label.setText(
            "%s　<span style='color:#2563eb'><b>卷数：</b>%d</span>　"
            "<b>已排：</b>%d 张　<b>利用率：</b>%s%s"
            % (self._info_text(self.scan_result), len(layout.rolls),
               layout.packed_count,
               _fmt_util(layout.overall_utilization), bound))

    def _layout_failed(self, msg: str):
        self._oversized = []
        self.btn_stop_layout.setVisible(False)
        self.lbl_layout_stat.clear()
        self._layout_started_at = None
        self._pending_fillers = []
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.lbl_status.setText("排版失败")
        if _platform_is_windows():
            QMessageBox.critical(self, "排版失败", msg[-4000:])

    def _post_layout_checks(self, layout: LayoutResult):
        # 卷内空档：状态栏常驻提示；利用率低于 95% 且还没补图时，再弹一次补图建议窗，
        # 直接给出补到 95% 所需的补图尺寸与面积。
        if layout.low_utilization_rolls:
            ratio = (layout.interior_free_area_cm2 /
                     max(1.0, layout.roll_width_cm * layout.total_used_length_cm))
            self.lbl_status.setText(
                "%s　卷内空档 %.2f㎡（%.1f%%）；卷尾剩余 %.0f mm（不计入利用率，详见左侧报表）"
                % (self.lbl_status.text(), layout.interior_free_area_cm2 / 10000.0,
                   ratio * 100, layout.tail_available_cm * 10.0))

        if layout.count_mismatch and _platform_is_windows():
            QMessageBox.warning(
                self, "张数核对不一致",
                "文件夹名标注 %d 张，本次已排入原图 %d 张，相差 %d 张。\n\n"
                "请查看报表中的「未排入清单 / 已排除清单」，确认是否漏图或多图。"
                % (layout.expected_count, layout.packed_count - layout.filler_packed_count,
                   abs(layout.expected_count - (layout.packed_count - layout.filler_packed_count))))

        if layout.overall_utilization < UTIL_TARGET and layout.filler_count == 0:
            self._warn_low_utilization(layout)

    def _warn_low_utilization(self, layout: LayoutResult):
        """利用率低于 95% 时弹窗，列出补满空档可达到的最优利用率与补图尺寸。"""
        if not _platform_is_windows():
            _diag_log("_warn_low_utilization skipped: non-windows platform, "
                      "avoid exec_ crash")
            self.lbl_status.setText(self.lbl_status.text()
                                    + "　（利用率低于 95%，补图建议详见左侧报表）")
            return
        plan = plan_fillers(layout)
        if plan is None or not plan.specs:
            return

        def mm(v: float) -> str:
            return "%.0f mm" % (v * 10.0)

        gain = (plan.projected_utilization - layout.overall_utilization) * 100
        lines = [
            "当前利用率 %s，本批用布 %s，卷内空档 %.2f㎡（可补空档 %.2f㎡）。"
            % (_fmt_util(layout.overall_utilization), mm(plan.used_length_cm),
               layout.interior_free_area_cm2 / 10000.0, plan.hole_area_cm2 / 10000.0),
            "补满卷内空档可达 %s（提升 %.1f 个百分点）。"
            % (_fmt_util(plan.projected_utilization), gain),
        ]
        reach = layout.reachable_utilization
        if reach is not None and reach < UTIL_TARGET:
            lines.append("本批参考有效宽度占比 %s（仅为参考、非可达值），"
                         "补图比继续重排更有效。" % _fmt_util(reach))
        if not plan.batch_can_fill:
            lines.append("本批图稿（最窄 %s）的长宽组合都放不进现有空档，"
                         "需要另补窄幅图稿。"
                         % mm(plan.min_artwork_side_cm))
        lines.append("")
        lines.append("建议补图（实际尺寸，可旋转；不是宽度上限）：")
        lines.append("已计入 %.1f mm 图间距；较短的图可能更宽。"
                     % (layout.gap_cm * 10.0))
        for spec in plan.specs[:6]:
            lines.append("　· " + spec.text)
        if len(plan.specs) > 6:
            lines.append("　… 共 %d 项，详见左侧报表" % len(plan.specs))
        lines.append("")
        lines.append("按以上尺寸补入后预计利用率 %s。"
                     % _fmt_util(plan.projected_utilization))

        box = QMessageBox(self)
        box.setWindowTitle("利用率低于 95%")
        box.setIcon(QMessageBox.Warning)
        box.setText("本批排版利用率 %s，低于 95%%。" % _fmt_util(layout.overall_utilization))
        box.setInformativeText("\n".join(lines))
        btn_fill = box.addButton("上传补图…", QMessageBox.AcceptRole)
        box.addButton("稍后处理", QMessageBox.RejectRole)
        _diag_log("_warn_low_utilization about to exec_")
        box.exec_()
        _diag_log("_warn_low_utilization exec_ returned")
        if box.clickedButton() is btn_fill:
            self.upload_fillers()

    def upload_fillers(self):
        if not _can_upload_fillers(self.layout_result):
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "选择补图", self._last_dir,
                                               "图稿 (*.jpg *.jpeg *.png)")
        if not paths:
            return
        existing = {i.path.resolve() for i in self.layout_result.items}
        unique = []
        seen = set()
        repeated = 0
        for name in paths:
            path = Path(name).resolve()
            if path in seen:
                continue
            seen.add(path)
            unique.append(path)
            if path in existing:
                repeated += 1
        if repeated:
            if QMessageBox.question(
                    self, "重复补图",
                    "所选文件中有 %d 张已在当前排版中（原图或已补图）。\n"
                    "是否再补入一张相同图稿？" % repeated,
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) != QMessageBox.Yes:
                return
        scan = scan_files(unique, label="补图")
        if scan.warnings:
            QMessageBox.warning(self, "补图读取提示", "\n".join(scan.warnings))
        if not scan.items:
            return
        if scan.mismatch_items:
            dlg = MismatchDialog(scan.mismatch_items, self)
            if dlg.exec_() != QDialog.Accepted or dlg.mode is None:
                return
            apply_exclusion(scan, dlg.mode == MismatchDialog.MODE_EXCLUDE)
        items = [i for i in scan.items if not i.excluded]
        if not items:
            return
        qty_dlg = ArtworkQuantityDialog(items, self, filler=True)
        if qty_dlg.exec_() != QDialog.Accepted:
            return
        quantities = qty_dlg.quantities
        # 按数量把每个文件展开成独立张数（同一标品只需上传一次），逐张分配连续编号
        next_index = max((i.index for i in self.layout_result.items), default=0) + 1
        clones: List[ImageItem] = []
        for item, qty in zip(items, quantities):
            qty = max(1, int(qty))
            clones.extend(self._expand_clones(item, qty, next_index))
            next_index += qty
        if not clones:
            return
        self._last_dir = str(unique[0].parent)
        self._previous_fill_count = self.layout_result.filler_packed_count
        layout = self.layout_result
        result = add_fillers(layout, clones)
        # 卷内空档放不下时，询问是否排到卷尾剩余（会延长实际用布）。
        placed = {p.item.index for r in result.rolls for p in r.placements}
        missing = [i for i in clones if i.index not in placed]
        tail_cm = layout.tail_available_cm
        if missing and tail_cm >= 5.0:
            if not self._fillers_use_tail:
                self._fillers_use_tail = QMessageBox.question(
                    self, "排到卷尾剩余？",
                    "卷内空档放不下 %d 张补图，但卷尾还剩约 %.0f mm 未用。\n"
                    "是否把这些补图排到卷尾？会延长实际用布，利用率按新的用布重算。"
                    % (len(missing), tail_cm * 10.0),
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes) == QMessageBox.Yes
            if self._fillers_use_tail:
                result = add_fillers(layout, clones, allow_tail=True)
        self._layout_done(result, post_checks=False)
        inserted = result.filler_packed_count - self._previous_fill_count
        if inserted:
            self.lbl_status.setText(
                "补图完成：%d 张插入空档/卷尾，原图位置未变；误传可点「删除补图…」撤回"
                % inserted)
            QMessageBox.information(
                self, "补图结果",
                "本次选择 %d 个文件共 %d 张，成功排入 %d 张（卷内空档优先）；"
                "未排入补图可在报表中查看。\n若选错文件，可点「删除补图…」撤回。"
                % (len(items), len(clones), inserted))
        else:
            self.lbl_status.setText("补图未排入：卷内空档和卷尾都放不下")
            QMessageBox.warning(
                self, "补图未排入",
                "本次选择的 %d 张补图都放不进卷内空档或卷尾剩余。\n"
                "原图位置与用布长度未变；如需撤回，可点「删除补图…」。" % len(clones))

    def delete_fillers(self):
        """删除当前排版中的补图；只移除补图块，不重排原图。"""
        layout = self.layout_result
        if layout is None or not layout.filler_indices:
            return
        dlg = FillerRemoveDialog(layout, self)
        if dlg.exec_() != QDialog.Accepted or not dlg.picked:
            return
        result = remove_fillers(layout, dlg.picked)
        self._layout_done(result, post_checks=False)
        self.lbl_status.setText(
            "已删除 %d 张补图；原图位置与用布长度不变，剩余补图 %d 张"
            % (len(dlg.picked), result.filler_count))

    # ---------------- 导出 ----------------
    def export_tiff(self):
        if self.layout_result is None:
            QMessageBox.information(self, "提示", "请先完成排版。")
            return
        if self.export_worker is not None and self.export_worker.isRunning():
            return

        default_dir = self._default_output_dir()
        batch_name = export_batch_name(self.scan_result.folder.name)
        default_path = default_dir / ("%s-1.tif" % batch_name)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 150dpi TIFF", str(default_path), "TIFF 图像 (*.tif *.tiff)",
            options=QFileDialog.DontConfirmOverwrite)
        if not path:
            return
        out_base = Path(path)
        if out_base.suffix.lower() not in (".tif", ".tiff"):
            out_base = out_base.with_suffix(".tif")
        stem = out_base.with_suffix("")
        if stem.name == batch_name + "-1":
            stem = stem.with_name(batch_name)
        comp_index = self.combo_comp.currentIndex()
        compression = ("lzw", "none", "zip")[comp_index]
        self._set_busy(True, "正在导出 TIFF…")
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_cancel.setVisible(True)
        self.export_worker = ExportWorker(self.layout_result, self.scan_result,
                                          stem, compression)
        self.export_worker.progress.connect(self._export_progress)
        self.export_worker.done.connect(self._export_done)
        self.export_worker.failed.connect(self._export_failed)
        self.export_worker.cancelled.connect(self._export_cancelled)
        self.export_worker.start()

    def _default_output_dir(self) -> Path:
        if self.scan_result is not None:
            candidate = self.scan_result.folder / "排版输出"
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                test = candidate / ".write_test"
                test.write_text("ok", encoding="utf-8")
                test.unlink()
                return candidate
            except OSError:
                pass
        desktop = Path.home() / "Desktop"
        return desktop if desktop.is_dir() else Path.home()

    def _export_progress(self, pct: int, msg: str):
        self.progress.setValue(pct)
        self.lbl_status.setText(msg)

    def _export_done(self, result: ExportResult):
        self._set_busy(False)
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.export_result = result
        self._set_report_html(build_report_html(self.layout_result, self.scan_result, result))
        total = sum(f.size_bytes for f in result.files)
        self.lbl_status.setText("导出完成：%d 个文件，共 %.2f GB"
                                % (len(result.files), total / 1e9))

        lines = ["已导出 %d 个文件，共 %.2f GB：" % (len(result.files), total / 1e9)]
        for f in result.files:
            lines.append("  %s（%d×%d，%.2f GB）%s"
                         % (f.path.name, f.width_px, f.height_px, f.size_bytes / 1e9,
                            "  ※切割线经过图稿" if f.cut_through_image else ""))
        if result.warnings:
            lines.append("")
            lines.append("分段说明：")
            lines.extend("  • " + w for w in result.warnings)

        box = QMessageBox(self)
        box.setWindowTitle("导出完成")
        box.setIcon(QMessageBox.Information)
        box.setText("TIFF 导出完成")
        box.setInformativeText("\n".join(lines))
        open_btn = box.addButton("打开输出文件夹", QMessageBox.ActionRole)
        box.addButton("关闭", QMessageBox.AcceptRole)
        box.exec_()
        if box.clickedButton() is open_btn and result.files:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(result.files[0].path.parent)))

    def _export_failed(self, msg: str):
        self._set_busy(False)
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.lbl_status.setText("导出失败")
        QMessageBox.critical(self, "导出失败", msg[-4000:])

    def _export_cancelled(self):
        self._set_busy(False)
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.lbl_status.setText("已取消导出")

    def _cancel_export(self):
        if self.export_worker is not None:
            self.export_worker.cancel_event.set()
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText("正在取消导出，请稍候…")

    # ---------------- 其它 ----------------
    def _select_printed_mode(self, enabled: bool):
        self.canvas.select_printed_mode = enabled
        self.canvas._rubber_origin = None
        self.canvas._rubber_current = None
        self.canvas.selected_printed.clear()
        self.canvas.selectionChanged.emit(0)
        self.canvas.setCursor(Qt.CrossCursor if enabled else Qt.ArrowCursor)
        self.canvas.update()
        self.select_hint.setVisible(enabled)
        if enabled:
            self._update_select_hint()
            self.select_hint.raise_()
            self.lbl_status.setText(
                '已进入框选模式：在预览中拖动框选多张图稿，单击切换单张；再点一次按钮退出。')
        else:
            self.lbl_status.setText('已退出框选模式。')

    def _update_select_hint(self):
        text = ('框选模式：拖动鼠标框选多张图稿；单击切换单张；'
                '按住 Ctrl/Shift 拖动可取消选择　已选 %d 张'
                % len(self.canvas.selected_printed))
        info = self._selection_group_info()
        if info and info[0] != "multi":
            _, bands, _n = info
            text += '　导出长 %.0f mm' % (sum(b - a for a, b in bands) * 10.0)
            if len(bands) > 1:
                text += '（%d 段合并）' % len(bands)
            text += '（仅含选中图稿）'
        elif info:
            text += '　（跨卷/多页，无法整段导出）'
        self.select_hint.setText(text)
        self.select_hint.adjustSize()

    def _selection_group_info(self):
        """按选中图稿计算导出横带：卷号、[(起, 止), ...]、选中张数。

        纵向首尾相接的选中图稿合成一段；中间隔开未选图稿的部分单独成段，
        导出时按顺序拼接，未选区域不写入 TIFF。
        返回 ("multi",) 表示选中图稿分布在不同卷/页，无法整段导出。
        """
        sel = self.canvas.selected_printed
        if not sel or self.layout_result is None:
            return None
        groups = []
        for roll in self.layout_result.rolls:
            hits = [p for p in roll.placements if p.item.index in sel]
            if hits:
                groups.append((roll, hits))
        if not groups:
            return None
        if len(groups) > 1:
            return ("multi",)
        roll, hits = groups[0]
        return roll.index, _cluster_bands(hits), len(hits)

    def _remaining_group_info(self):
        """未选图稿按卷/页顺序、纵向连续段合并后的导出信息。

        返回 (segments, 张数, 总长 mm)，segments 为 [(卷号, 起 cm, 止 cm), ...]；
        没有剩余图稿时返回 None。跨页时按页序拼接成一张连续 TIFF。
        """
        if self.layout_result is None:
            return None
        sel = self.canvas.selected_printed
        segments = []
        count = 0
        for roll in self.layout_result.rolls:
            hits = [p for p in roll.placements if p.item.index not in sel]
            if not hits:
                continue
            count += len(hits)
            segments.extend((roll.index, a, b) for a, b in _cluster_bands(hits))
        if not segments:
            return None
        total_mm = sum(b - a for _, a, b in segments) * 10.0
        return segments, count, total_mm

    def _printed_selection_changed(self, count: int):
        self.btn_remove_printed.setText('删除图稿（%d）' % count)
        self.btn_remove_printed.setEnabled(bool(count) and self.canvas.select_printed_mode)
        info = self._selection_group_info()
        span_ok = bool(info) and info[0] != "multi"
        self._sel_export_span = (info[0], info[1]) if span_ok else None
        self.btn_export_sel.setEnabled(bool(span_ok) and self.canvas.select_printed_mode)
        rest = self._remaining_group_info()
        self._rest_export_info = rest
        self.btn_export_rest.setEnabled(bool(rest) and self.canvas.select_printed_mode)
        if self.canvas.select_printed_mode:
            self._update_select_hint()
        if count and self.canvas.select_printed_mode:
            if span_ok:
                _, bands, n = info
                length_mm = sum(b - a for a, b in bands) * 10.0
                merged = ('，%d 段合并成一张' % len(bands)) if len(bands) > 1 else ''
                self.lbl_status.setText(
                    '已选 %d 张，合并导出长 %.0f mm%s；仅导出选中图稿，未选图稿不会包含。'
                    % (n, length_mm, merged))
            elif info and info[0] == "multi":
                self.lbl_status.setText(
                    '选中图稿分布在多卷/多页，无法整段导出；请只选同一卷内的一组图。')

    def _ask_export_path(self, title: str, default_name: str):
        default_path = self._default_output_dir() / default_name
        path, _ = QFileDialog.getSaveFileName(
            self, title, str(default_path),
            "TIFF 图像 (*.tif *.tiff)", options=QFileDialog.DontConfirmOverwrite)
        if not path:
            return None
        out_base = Path(path)
        if out_base.suffix.lower() in (".tif", ".tiff"):
            out_base = out_base.with_suffix("")
        return out_base

    def export_selected_group(self):
        """把框选的一组图稿按实际用布长度导出，多段时合并成一张 TIFF。"""
        if self.layout_result is None or self.scan_result is None:
            return
        if self.export_worker is not None and self.export_worker.isRunning():
            return
        info = self._selection_group_info()
        if not info or info[0] == "multi":
            return
        roll_index, bands, _count = info
        selected_indices = self.canvas.selected_printed.copy()
        total_mm = sum(b - a for a, b in bands) * 10.0
        batch_name = export_batch_name(self.scan_result.folder.name)
        if len(bands) > 1:
            default_name = "%s-节选-%d段-%.0fmm.tif" % (batch_name, len(bands), total_mm)
        else:
            default_name = "%s-节选-%.0f~%.0fmm.tif" % (
                batch_name, bands[0][0] * 10.0, bands[0][1] * 10.0)
        out_base = self._ask_export_path("导出选中图稿 TIFF", default_name)
        if out_base is None:
            return
        compression = ("lzw", "none", "zip")[self.combo_comp.currentIndex()]
        self._set_busy(True, "正在导出选中图稿（合并后 %.0f mm）…" % total_mm)
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_cancel.setVisible(True)
        self.export_worker = ExportSliceWorker(
            self.layout_result, [(roll_index, a, b) for a, b in bands],
            out_base, compression,
            selected_indices=selected_indices)
        self.export_worker.progress.connect(self._export_progress)
        self.export_worker.done.connect(self._export_slice_done)
        self.export_worker.failed.connect(self._export_failed)
        self.export_worker.cancelled.connect(self._export_cancelled)
        self.export_worker.start()

    def export_remaining_artworks(self):
        """把未选图稿按纵向连续段合并成一张连续 TIFF（跨页按页序拼接）。"""
        if self.layout_result is None or self.scan_result is None:
            return
        if self.export_worker is not None and self.export_worker.isRunning():
            return
        info = self._remaining_group_info()
        if not info:
            return
        segments, _count, total_mm = info
        batch_name = export_batch_name(self.scan_result.folder.name)
        if len(segments) == 1:
            _, a, b = segments[0]
            default_name = "%s-剩余-%.0f~%.0fmm.tif" % (
                batch_name, a * 10.0, b * 10.0)
        else:
            default_name = "%s-剩余-%d段-%.0fmm.tif" % (
                batch_name, len(segments), total_mm)
        out_base = self._ask_export_path("导出剩余图稿 TIFF", default_name)
        if out_base is None:
            return
        compression = ("lzw", "none", "zip")[self.combo_comp.currentIndex()]
        # 剩余段边界只按未选图稿的上下缘计算，已选图稿可能正好跨在边界上；
        # 导出前先剔除已选图稿，否则切缝校验会误报「图稿跨越」。
        sel = set(self.canvas.selected_printed)
        remaining = {p.item.index for r in self.layout_result.rolls
                     for p in r.placements if p.item.index not in sel}
        self._set_busy(True, "正在导出剩余图稿（合并后 %.0f mm）…" % total_mm)
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_cancel.setVisible(True)
        self.export_worker = ExportSliceWorker(
            self.layout_result, segments, out_base, compression,
            selected_indices=remaining)
        self.export_worker.progress.connect(self._export_progress)
        self.export_worker.done.connect(self._export_remaining_done)
        self.export_worker.failed.connect(self._export_failed)
        self.export_worker.cancelled.connect(self._export_cancelled)
        self.export_worker.start()

    def _export_slice_done(self, result: ExportResult):
        self._finish_export_dialog(result, "节选导出完成", "选中图稿已导出",
                                   "文件仅包含选中的图稿；未选图稿未写入，所有选中图稿均完整保留。")

    def _export_remaining_done(self, result: ExportResult):
        self._finish_export_dialog(result, "剩余图稿导出完成", "剩余图稿已导出",
                                   "文件仅包含未选中的剩余图稿；已选图稿未写入，所有剩余图稿均完整保留。")

    def _finish_export_dialog(self, result, title: str, summary: str, note: str):
        self._set_busy(False)
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        total = sum(f.size_bytes for f in result.files)
        lines = ["已导出 %d 个文件，共 %.2f MB：" % (len(result.files), total / 1e6)]
        for f in result.files:
            lines.append("  %s（%d×%d，用布 %.0f mm）"
                         % (f.path.name, f.width_px, f.height_px,
                            f.height_px / 5.90551))
        lines.append("")
        lines.append(note)
        lines.extend(result.warnings)
        self.lbl_status.setText("%s：%d 个文件" % (title, len(result.files)))
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Information)
        box.setText(summary)
        box.setInformativeText("\n".join(lines))
        open_btn = box.addButton("打开输出文件夹", QMessageBox.ActionRole)
        box.addButton("关闭", QMessageBox.AcceptRole)
        box.exec_()
        if box.clickedButton() is open_btn and result.files:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(result.files[0].path.parent)))

    def remove_printed(self):
        if self.layout_result is None or self.scan_result is None:
            return
        selected = self.canvas.selected_printed.copy()
        if not selected:
            return
        if QMessageBox.question(self, '移除已打印图稿',
                '将从当前批次移除 %d 张图稿，原文件不会删除。\n剩余图稿需重新排版后才能导出。\n\n确认移除？' % len(selected),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        # 补图只存在于排版结果中，不能并入剩余批次，否则重排时会被当成原图参与排版。
        filler_ids = set(self.layout_result.filler_indices)
        items = list(self.scan_result.items)
        seen = {i.path.resolve() for i in items}
        for item in self.layout_result.items:
            if item.index in filler_ids:
                continue
            if item.path.resolve() not in seen:
                items.append(item)
                seen.add(item.path.resolve())
        remaining = [i for i in items if i.index not in selected]
        scan = ScanResult(self.scan_result.folder, remaining, None,
                          '已移除已打印图稿，剩余图稿待重排', list(self.scan_result.warnings))
        self._load_scan(scan, self.edit_path.text() + '（打印中断后剩余图稿）')
        self.lbl_status.setText('已移除 %d 张，剩余 %d 张；点击「开始排版」。' % (len(selected), len(remaining)))

    def _set_busy(self, busy: bool, status: Optional[str] = None):
        self.btn_choose.setEnabled(not busy)
        self.btn_choose_files.setEnabled(not busy)
        self.btn_fill.setEnabled(not busy and _can_upload_fillers(self.layout_result))
        self.btn_remove_fill.setEnabled(not busy and self.layout_result is not None and bool(self.layout_result.filler_indices))
        self.btn_start.setEnabled(not busy)
        self.btn_optimize.setEnabled(not busy)
        self.btn_reference.setEnabled(not busy and self.scan_result is not None)
        self.btn_select_printed.setEnabled(not busy and self.layout_result is not None and bool(self.layout_result.packed_count))
        if busy:
            self.btn_select_printed.setChecked(False)
        self.btn_export.setEnabled(not busy and bool(self.layout_result and self.layout_result.packed_count))
        self.chk_combos.setEnabled(
            (not busy) and self.layout_result is not None
            and bool(self.layout_result.packed_count))
        self.btn_leftover.setEnabled(
            (not busy) and self.layout_result is not None
            and bool(self.layout_result.packed_count))
        self.btn_export_sel.setEnabled(
            (not busy) and self._sel_export_span is not None
            and self.canvas.select_printed_mode)
        self.btn_export_rest.setEnabled(
            (not busy) and self._rest_export_info is not None
            and self.canvas.select_printed_mode)
        self.btn_new.setEnabled(True)
        self.combo_width.setEnabled(not busy)
        self.spin_length.setEnabled(not busy)
        self.spin_gap.setEnabled(not busy)
        self.combo_mode.setEnabled(not busy)
        self.combo_budget.setEnabled(not busy)
        self.combo_comp.setEnabled(not busy)
        if status:
            self.lbl_status.setText(status)

    def _toggle_combinations(self, enabled: bool):
        self.canvas.set_show_combinations(enabled)
        if enabled:
            self.lbl_status.setText(
                "已显示组合分段：红色虚线为可整幅裁切的分界，标签是该组合的用布长度。")
        else:
            self.lbl_status.setText("已隐藏组合分段。")

    def open_leftover_dialog(self):
        if self.layout_result is None or not self.layout_result.rolls:
            QMessageBox.information(self, "提示", "请先完成排版。")
            return
        batch = export_batch_name(self.scan_result.folder.name) if self.scan_result else "排版"
        if not self.chk_combos.isChecked():
            self.chk_combos.setChecked(True)
        dlg = LeftoverDialog(self.layout_result, canvas=self.canvas, batch_name=batch,
                             default_dir=self._default_output_dir(), parent=self)
        dlg.exec_()

    def _fit_preview(self):
        if not self.layout_result or not self.layout_result.rolls:
            return
        vp = self.scroll.viewport()
        self.canvas.set_scale(self.canvas.fit_scale(max(400, vp.width() - 24),
                                                   max(300, vp.height() - 24)))
        # 自动跳到卷首，让视图正好只显示实际用布的那一段
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def _save_roll_width(self):
        text = self.combo_width.currentText().strip()
        if re.fullmatch(r"\d+(?:\.\d+)?\s*(?:mm)?", text, re.IGNORECASE) and _parse_width_cm(text) > 0:
            settings = QSettings("AutoLayoutTool", "图稿自动智能排版")
            settings.setValue("roll_width", text)
            settings.sync()

    def _save_roll_length(self):
        settings = QSettings("AutoLayoutTool", "图稿自动智能排版")
        settings.setValue("roll_length", self.spin_length.value())
        settings.sync()

    def open_new_window(self):
        self._save_roll_width()
        self._save_roll_length()
        win = MainWindow()
        win.move(self.x() + 40, self.y() + 40)
        win.show()
        return win

    def closeEvent(self, event):  # noqa: N802
        if self.export_worker is not None and self.export_worker.isRunning():
            ret = QMessageBox.question(self, "正在导出", "导出尚未完成，确定停止并退出？",
                                       QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                event.ignore()
                return
            self.export_worker.cancel_event.set()
            self.export_worker.wait(8000)
        if self.reference_worker is not None and self.reference_worker.isRunning():
            # 识别线程只有收到停止信号才会尽快退出，直接销毁会触发 QThread 崩溃。
            self.reference_worker.stop_event.set()
            self.lbl_status.setText('正在停止参考图识别，请稍后关闭窗口。')
            event.ignore()
            return
        if self.layout_worker is not None and self.layout_worker.isRunning():
            self.layout_worker.stop_event.set()
            self.lbl_status.setText('正在完成当前轮并停止排版，请稍后关闭窗口。')
            event.ignore()
            return
        self.canvas.shutdown()
        if self in _WINDOWS:
            _WINDOWS.remove(self)
        event.accept()
