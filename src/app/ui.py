# -*- coding: utf-8 -*-
"""PyQt5 界面：批次选择、排版、预览、报表、导出与多窗口。"""
from __future__ import annotations

import multiprocessing as mp
import queue
import threading
import traceback
from collections import Counter, OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import List, Optional

from PIL import Image, ImageOps
from PyQt5.QtCore import QRectF, QSize, Qt, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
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
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .exporter import ExportCancelled, export_layout
from .models import UTIL_TARGET, ExportResult, ImageItem, LayoutResult, ScanResult
from .packer import add_fillers, build_layout, plan_fillers, remove_fillers
from .anytime import search_until_stopped
from .parallel_pack import run_parallel_best
from .layout_history import fingerprint, choose_and_save
from .report import build_report_html
from .naming import natural_key
from .scanner import SUPPORTED_EXTS, apply_exclusion, scan_files, scan_folder

_WINDOWS: List["MainWindow"] = []

PALETTE = [
    "#8ab6e8", "#f5b26b", "#8fd694", "#ef8ba3", "#9b9ff0", "#f3d06a",
    "#78cfc3", "#dd8f8f", "#a9c979", "#c39ce0", "#eca8c6", "#9ec7dd",
]


def _fmt_util(v: float) -> str:
    return "%.1f%%" % (v * 100)


def _can_upload_fillers(layout: Optional[LayoutResult]) -> bool:
    """当前排版是否还能补图。

    利用率达到 95% 后，只要卷内仍有 ≥5cm 的可补空档，就允许继续补图；
    利用率低于 95% 时保持原有行为。
    """
    if layout is None or not layout.rolls:
        return False
    return layout.overall_utilization < UTIL_TARGET or layout.max_fillable_hole_cm >= 5.0


from .pages import build_fixed_pages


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
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)


class ParallelLayoutWorker(QThread):
    """自动搜索模式下并行跑两种图序，取较优者（墙钟≈单次排版）。"""

    progress = pyqtSignal(str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, scan: ScanResult, width_cm: float, length_cm: float,
                 gap_cm: float, single_roll: bool = False,
                 page_mode: bool = False, cpsat_cutting: bool = False):
        super().__init__()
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

    def _pump_progress(self):
        while not self._pump_stop.is_set():
            try:
                order, msg = self._progress_q.get(timeout=0.3)
            except queue.Empty:
                continue
            self.progress.emit('双路并行 · %s：%s' % (order, msg))

    def run(self):
        pump = threading.Thread(target=self._pump_progress, daemon=True)
        pump.start()
        try:
            try:
                history_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                          self.gap_cm, self.single_roll,
                                          self.page_mode, self.cpsat_cutting)
            except OSError:
                history_key = None

            self.progress.emit('双路并行：文件名序 / 长边降序 同时排版，取较优方案…')
            result = run_parallel_best(
                self._ctx, self.scan, self.width_cm, self.length_cm, self.gap_cm,
                self.single_roll, self.page_mode, self.cpsat_cutting,
                self.stop_event, self._progress_q)

            if history_key is not None:
                try:
                    current_key = fingerprint(self.scan, self.width_cm, self.length_cm,
                                              self.gap_cm, self.single_roll,
                                              self.page_mode, self.cpsat_cutting)
                    if current_key == history_key:
                        result = choose_and_save(self.scan, result, history_key)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)
        finally:
            self._pump_stop.set()
            pump.join(1.0)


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
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        else:
            self.done.emit(result)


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
            "以下图稿的「文件名规格 + 10mm」与实际像素尺寸（150dpi）偏差超过 10mm。\n"
            "按规则暂不排入，请确认处理方式：按实际尺寸排入，或本次排除这些图。"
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


class DetailDialog(QDialog):
    """完整排版明细（比左侧报表更宽，便于核对）。"""

    def __init__(self, layout: LayoutResult, parent=None):
        super().__init__(parent)
        self.setWindowTitle("排版明细")
        self.resize(1180, 640)
        v = QVBoxLayout(self)
        tip = QLabel("坐标原点在卷面左上角；尺寸为放置后的含出血尺寸；↻ 表示旋转 90°。")
        tip.setStyleSheet("color:#5b6676;")
        v.addWidget(tip)
        table = QTableWidget(0, 8)
        table.setHorizontalHeaderLabels(
            ["编号", "卷", "X(mm)", "Y(mm)", "放置尺寸(mm)", "旋转", "实际尺寸(mm)", "文件名"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setWordWrap(False)
        rows = []
        for r in layout.rolls:
            for p in r.placements_sorted():
                rows.append((p, r))
        table.setRowCount(len(rows))
        widths = [55, 45, 70, 70, 120, 60, 120, 600]
        for i, w in enumerate(widths):
            table.setColumnWidth(i, w)
        for row, (p, r) in enumerate(rows):
            values = [str(p.item.index), str(r.index), "%.2f" % (p.x_cm * 10), "%.2f" % (p.y_cm * 10),
                      "%.1f×%.1f" % (p.w_cm * 10, p.h_cm * 10), "90°" if p.rotated else "0°",
                      "%.1f×%.1f" % (p.item.actual_w_cm * 10, p.item.actual_h_cm * 10),
                      ("[补图] " if p.item.index in layout.filler_indices else "") + p.item.filename]
            for col, val in enumerate(values):
                cell = QTableWidgetItem(val)
                if col == 7:
                    cell.setToolTip(p.item.filename)
                table.setItem(row, col, cell)
        v.addWidget(table, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        v.addLayout(btns)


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


class FillerQuantityDialog(QDialog):
    """上传补图时为每个文件指定数量，避免重复上传相同尺寸的图稿。"""

    def __init__(self, items: List[ImageItem], parent=None):
        super().__init__(parent)
        self.setWindowTitle("补图数量")
        self.resize(580, 360)
        self._spins: List[QSpinBox] = []
        v = QVBoxLayout(self)
        tip = QLabel("为每张补图指定要排入的数量（打印标品时同一文件只需上传一次，"
                     "在此输入数量即可）。数量 ≥ 1。")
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

    @property
    def quantities(self) -> List[int]:
        return [s.value() for s in self._spins]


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
            im = im.convert("RGB")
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
            header = "第 %d 卷　%d 张　利用率 %s　用布 %.0f mm（卷长上限 %.0f mm）" % (
                roll.index, len(roll.placements), _fmt_util(roll.utilization_used),
                roll.used_length_cm * 10.0, roll.max_length_cm * 10.0)
            if self.layout_result.page_mode:
                header = "第 %d 页　%d 张　利用率 %s　用布 %.0f mm / 页面 %.0f mm" % (
                    roll.index, len(roll.placements), _fmt_util(roll.utilization_used),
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

            y = top + roll_h + self.ROLL_GAP

        # 图例说明
        p.setFont(font_small)
        p.setPen(QColor("#7a8595"))
        p.drawText(QRectF(x0, y - 4, 1200, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   "卷宽横向、卷长向下（0 在卷头）；蓝线 = 实际用布长度；↻ = 图稿旋转 90°；"
                   "滚轮缩放、按住左键拖动平移")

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


class SkeletonPatternDialog(QDialog):
    """骨架模式：查看/刷新自动聚类结果，配置利用率阈值。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("骨架模式")
        self.resize(900, 720)
        from .skeleton_cluster import (auto_pattern_dir, config_path, history_dir,
                                       load_config, save_config)
        self._auto_pattern_dir = auto_pattern_dir
        self._history_dir = history_dir
        self._config_path = config_path
        self._load_config = load_config
        self._save_config = save_config
        cfg = load_config()

        layout = QVBoxLayout(self)
        tip = QLabel(
            "从历史布局自动提取高利用率骨架。阈值越高越严格；\n"
            "只有达到阈值的布局才会进入聚类，保存新布局后会自动增量刷新。"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        row = QHBoxLayout()
        row.addWidget(QLabel("利用率阈值"))
        self.spin_threshold = QDoubleSpinBox()
        self.spin_threshold.setRange(80.0, 100.0)
        self.spin_threshold.setDecimals(0)
        self.spin_threshold.setSuffix(" %")
        self.spin_threshold.setValue(cfg["threshold"] * 100.0)
        self.spin_threshold.setFixedWidth(90)
        row.addWidget(self.spin_threshold)
        row.addSpacing(16)
        row.addWidget(QLabel("最少图稿"))
        self.spin_min = QSpinBox()
        self.spin_min.setRange(1, 999)
        self.spin_min.setValue(cfg["min_items"])
        self.spin_min.setFixedWidth(80)
        row.addWidget(self.spin_min)
        row.addStretch(1)
        layout.addLayout(row)

        self.lbl_status = QLabel()
        self.lbl_status.setWordWrap(True)
        layout.addWidget(self.lbl_status)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["名称", "利用率", "图数", "页数", "列数", "长条短边(cm)",
             "候选/采用", "加/删列", "最近批次"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setColumnWidth(0, 170)
        self.table.setColumnWidth(1, 70)
        self.table.setColumnWidth(2, 55)
        self.table.setColumnWidth(3, 50)
        self.table.setColumnWidth(4, 50)
        self.table.setColumnWidth(5, 160)
        self.table.setColumnWidth(6, 90)
        self.table.setColumnWidth(7, 65)
        self.table.setColumnWidth(8, 150)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMaximumHeight(180)
        layout.addWidget(self.table, 1)

        batch_row = QHBoxLayout()
        batch_row.addWidget(QLabel("按批次查看"))
        self.combo_batch = QComboBox()
        self.combo_batch.setMinimumWidth(240)
        self.combo_batch.currentIndexChanged.connect(self._fill_events)
        batch_row.addWidget(self.combo_batch)
        batch_row.addStretch(1)
        layout.addLayout(batch_row)

        self.event_table = QTableWidget(0, 6)
        self.event_table.setHorizontalHeaderLabels(
            ["时间", "批次", "模式", "动作", "利用率", "加/删列"])
        self.event_table.verticalHeader().setVisible(False)
        self.event_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.event_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.event_table.setColumnWidth(0, 145)
        self.event_table.setColumnWidth(1, 220)
        self.event_table.setColumnWidth(2, 150)
        self.event_table.setColumnWidth(3, 55)
        self.event_table.setColumnWidth(4, 70)
        self.event_table.horizontalHeader().setStretchLastSection(True)
        self.event_table.setMaximumHeight(160)
        layout.addWidget(self.event_table, 1)

        btns = QHBoxLayout()
        self.btn_refresh = QPushButton("立即增量刷新")
        self.btn_refresh.setObjectName("primary")
        self.btn_refresh.clicked.connect(lambda: self._refresh(False))
        self.btn_full = QPushButton("全量重建")
        self.btn_full.clicked.connect(lambda: self._refresh(True))
        self.btn_open = QPushButton("打开模式目录")
        self.btn_open.clicked.connect(self._open_dir)
        self.btn_clear = QPushButton("清空统计")
        self.btn_clear.clicked.connect(self._clear_stats)
        self.btn_export = QPushButton("导出统计…")
        self.btn_export.clicked.connect(self._export_stats)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_refresh)
        btns.addWidget(self.btn_full)
        btns.addWidget(self.btn_open)
        btns.addWidget(self.btn_clear)
        btns.addWidget(self.btn_export)
        btns.addStretch(1)
        btns.addWidget(b_close)
        layout.addLayout(btns)

        self._update_status()

    def _values(self):
        return (self.spin_threshold.value() / 100.0, self.spin_min.value())

    def _update_status(self):
        try:
            from .skeleton_patterns import load_patterns
            from .skeleton_cluster import load_config
            from .skeleton_stats import load_stats
            cfg = load_config()
            patterns = load_patterns()
            stats = load_stats().get("patterns", {})
            try:
                history_count = len(list(self._history_dir().glob("*.json")))
            except OSError:
                history_count = 0
            self.table.setRowCount(0)
            for p in patterns:
                pages = 0
                for e in p.get("items") or []:
                    try:
                        pages = max(pages, int(e.get("page", 1)))
                    except (TypeError, ValueError):
                        pass
                util = p.get("source_utilization")
                name = str(p.get("name") or "未命名")
                st = stats.get(name) or {}
                attempts = int(st.get("attempts", 0) or 0)
                adopted = int(st.get("adopted", 0) or 0)
                if attempts:
                    rate = int(round(adopted * 100.0 / attempts))
                    hit = "%d/%d %d%%" % (attempts, adopted, rate)
                else:
                    hit = "-"
                delta = ("%d/%d" % (int(st.get("added", 0) or 0),
                                   int(st.get("removed", 0) or 0))
                         if st else "-")
                values = [
                    name,
                    ("%.1f%%" % (float(util) * 100)) if util is not None else "-",
                    str(len(p.get("items") or [])),
                    str(pages),
                    str(len(p.get("columns") or [])),
                    ", ".join("%g" % float(v) for v in (p.get("long_bar_widths") or [])),
                    hit,
                    delta,
                    str(st.get("last_batch") or "-"),
                ]
                row = self.table.rowCount()
                self.table.insertRow(row)
                for col, value in enumerate(values):
                    self.table.setItem(row, col, QTableWidgetItem(value))
            self.lbl_status.setText(
                "当前：历史布局 %d 个，已加载骨架模式 %d 个。\n"
                "阈值 %.0f%%，最少 %d 张；保存新布局后自动增量刷新。\n"
                "多页模式与单卷模式生效；列宽/列位置会按当前批次重新压实。\n"
                "缓存：%s" % (history_count, len(patterns), cfg["threshold"] * 100,
                              cfg["min_items"], self._config_path())
            )
            self._fill_events()
        except Exception as exc:
            self.lbl_status.setText("读取骨架模式失败：%s" % exc)

    def _fill_events(self):
        try:
            from .skeleton_stats import load_stats
            events = load_stats().get("events", [])
            current = self.combo_batch.currentData()
            batches = sorted({str(e.get("batch", "")) for e in events
                              if e.get("batch")})
            self.combo_batch.blockSignals(True)
            self.combo_batch.clear()
            self.combo_batch.addItem("全部批次", None)
            for batch in batches:
                self.combo_batch.addItem(batch, batch)
            idx = self.combo_batch.findData(current)
            self.combo_batch.setCurrentIndex(max(0, idx))
            self.combo_batch.blockSignals(False)

            selected = self.combo_batch.currentData()
            shown = [e for e in events
                     if selected is None or e.get("batch") == selected]
            self.event_table.setRowCount(0)
            for e in reversed(shown):
                values = [
                    str(e.get("time", "")),
                    str(e.get("batch", "")),
                    str(e.get("name", "")),
                    str(e.get("action", "")),
                    "%.1f%%" % (float(e.get("utilization", 0.0)) * 100),
                    "%d/%d" % (int(e.get("added", 0)), int(e.get("removed", 0))),
                ]
                row = self.event_table.rowCount()
                self.event_table.insertRow(row)
                for col, value in enumerate(values):
                    self.event_table.setItem(row, col, QTableWidgetItem(value))
        except Exception:
            pass

    def _clear_stats(self):
        if QMessageBox.question(
                self, "清空统计",
                "确定清空所有骨架模式的命中、采用和批次记录吗？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            from .skeleton_stats import clear_stats
            clear_stats()
            self._update_status()
        except Exception as exc:
            QMessageBox.warning(self, "清空失败", str(exc))

    def _export_stats(self):
        try:
            from datetime import datetime
            from .skeleton_stats import export_stats
            default = "skeleton_stats_%s.json" % datetime.now().strftime("%Y%m%d")
            path, _ = QFileDialog.getSaveFileName(
                self, "导出骨架统计", default, "JSON (*.json)")
            if not path:
                return
            if export_stats(path):
                QMessageBox.information(self, "导出完成", "统计已导出到：\n%s" % path)
            else:
                QMessageBox.warning(self, "导出失败", "无法写入文件：%s" % path)
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def _refresh(self, force: bool):
        threshold, min_items = self._values()
        self._save_config(threshold, min_items)
        self.btn_refresh.setEnabled(False)
        self.btn_full.setEnabled(False)
        try:
            from .skeleton_cluster import auto_cluster
            written = auto_cluster(threshold=threshold, min_items=min_items, force=force)
            self._update_status()
            self.lbl_status.setText(
                self.lbl_status.text() + "\n本次%s：写入 %d 个自动模式。" % (
                    "全量重建" if force else "增量刷新", len(written)))
        except Exception as exc:
            QMessageBox.warning(self, "刷新失败", str(exc))
        finally:
            self.btn_refresh.setEnabled(True)
            self.btn_full.setEnabled(True)

    def _open_dir(self):
        try:
            path = self._auto_pattern_dir()
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except OSError:
            pass


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.scan_result: Optional[ScanResult] = None
        self.layout_result: Optional[LayoutResult] = None
        self.export_result: Optional[ExportResult] = None
        self.layout_worker: Optional[LayoutWorker] = None
        self.export_worker: Optional[ExportWorker] = None
        self._last_dir = str(Path.home())
        self._pending_fillers: List[ImageItem] = []
        self._fillers_use_tail = False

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
        self.btn_choose = QPushButton("选择批次文件夹…")
        self.btn_choose.setMinimumWidth(150)
        self.btn_choose.clicked.connect(self.choose_folder)
        self.btn_choose_files = QPushButton("选择图稿文件…")
        self.btn_choose_files.setMinimumWidth(126)
        self.btn_choose_files.setToolTip("单选或多选 JPG/PNG 图稿；在文件对话框中按 Ctrl+A 可全选当前文件夹内的图稿")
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
        self.combo_width.addItems(["1440 mm", "1620 mm"])
        self.combo_width.setEditable(True)
        self.combo_width.setFixedWidth(100)
        row2.addWidget(self.combo_width)
        row2.addWidget(QLabel("卷长"))
        self.spin_length = QDoubleSpinBox()
        self.spin_length.setRange(100.0, 200000.0)
        self.spin_length.setDecimals(0)
        self.spin_length.setSingleStep(1000.0)
        self.spin_length.setValue(30000.0)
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
        row2.addWidget(QLabel("搜索预算"))
        self.combo_budget = QComboBox()
        self.combo_budget.addItems(["自动搜索", "关闭", "3 秒", "5 秒", "10 秒", "20 秒", "60 秒"])
        self.combo_budget.setCurrentText("自动搜索")
        self.combo_budget.setFixedWidth(90)
        self.combo_budget.setToolTip("自动搜索会逐轮加大搜索预算；达到 95% 且连续 4 轮未改进，"
                                     "或搜索达到 150 秒后自动采用最佳方案。低于 95% 时会继续加深搜索，"
                                     "也可随时点「停止并采用最优」。")
        row2.addWidget(self.combo_budget)
        self.chk_cpsat = QCheckBox("切割树优化")
        self.chk_cpsat.setToolTip("额外用 CP-SAT 切割树尝试更紧凑排布。\n"
                                  "单页模式每轮最多约 10 秒；多页模式逐页尝试、整轮合计最多约 20 秒。\n"
                                  "只在结果更优时采用，不会让原有排版结果变差。\n"
                                  "默认开启；如需完全复现旧结果可取消勾选。")
        self.chk_cpsat.setChecked(True)
        row2.addWidget(self.chk_cpsat)
        row2.addWidget(QLabel("排版模式"))
        self.combo_mode = QComboBox()
        self.combo_mode.addItems(["多页", "单页"])
        self.combo_mode.setCurrentText("多页")
        self.combo_mode.setFixedWidth(76)
        self.combo_mode.setToolTip("多页：以卷长作为每页长度，自动逐页排完全部图稿\n"
                                   "单页：只把当前这一页排满，排不下的图稿列入未排清单，"
                                   "可点击「新窗口排剩余图稿」接着排")
        row2.addWidget(self.combo_mode)
        row2.addWidget(QLabel("压缩"))
        self.combo_comp = QComboBox()
        self.combo_comp.addItems(["LZW 无损（推荐）", "无压缩（兼容性最好）", "ZIP 无损"])
        self.combo_comp.setFixedWidth(150)
        self.combo_comp.setToolTip("LZW/ZIP 为无损压缩，不改变图稿颜色；无压缩兼容性最好但文件最大")
        row2.addWidget(self.combo_comp)
        row2.addStretch(1)
        self.btn_skeleton = QPushButton("骨架模式…")
        self.btn_skeleton.setMinimumWidth(96)
        self.btn_skeleton.setToolTip("查看/刷新从高利用率历史自动提取的列骨架模式，并配置聚类阈值")
        self.btn_skeleton.clicked.connect(self.open_skeleton_patterns)
        row2.addWidget(self.btn_skeleton)
        self.btn_start = QPushButton("开始排版")
        self.btn_start.setObjectName("primary")
        self.btn_start.setMinimumWidth(96)
        self.btn_start.clicked.connect(self.start_layout)
        self.btn_stop_layout = QPushButton("停止并采用最优")
        self.btn_stop_layout.setVisible(False)
        self.btn_stop_layout.clicked.connect(self.stop_layout)
        self.btn_export = QPushButton("导出 TIFF…")
        self.btn_export.setMinimumWidth(104)
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self.export_tiff)
        self.btn_open_rest = QPushButton("新窗口排剩余图稿")
        self.btn_open_rest.setMinimumWidth(142)
        self.btn_open_rest.setEnabled(False)
        self.btn_open_rest.setToolTip("把本页未排入的图稿直接带入新窗口，继承当前参数并自动继续排版；原窗口保持不变")
        self.btn_open_rest.clicked.connect(self.open_remaining_window)
        self.btn_new = QPushButton("新建窗口")
        self.btn_new.setMinimumWidth(82)
        self.btn_new.clicked.connect(self.open_new_window)
        row2.addWidget(self.btn_start)
        row2.addWidget(self.btn_stop_layout)
        row2.addWidget(self.btn_export)
        row2.addWidget(self.btn_open_rest)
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
            "双击「数量」可修改补图数量；双击其它列删除：补图移除该组补图块；原图会从批次移除，需重新排版")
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

        zoom_row = QHBoxLayout()
        zoom_row.setSpacing(6)
        self.btn_select_printed = QPushButton('选择图稿')
        self.btn_select_printed.setObjectName('selectMode')
        self.btn_select_printed.setToolTip('选择已打印图稿：开启后在预览中拖动可一次框选多张图稿；单击可切换单张')
        self.btn_select_printed.setCheckable(True)
        self.btn_select_printed.setEnabled(False)
        self.btn_select_printed.toggled.connect(self._select_printed_mode)
        zoom_row.addWidget(self.btn_select_printed)
        self.btn_remove_printed = QPushButton('删除图稿（0）')
        self.btn_remove_printed.setToolTip('删除本次排版中选中的已打印图稿')
        self.btn_remove_printed.setEnabled(False)
        self.btn_remove_printed.clicked.connect(self.remove_printed)
        zoom_row.addWidget(self.btn_remove_printed)
        zoom_row.addStretch(1)
        self.btn_fit = QPushButton("适应窗口")
        self.btn_fit.setToolTip("按实际用布长度适应视图（卷尾未用空白不计入）")
        self.btn_fit.clicked.connect(self._fit_preview)
        zoom_row.addWidget(self.btn_fit)
        self.btn_detail = QPushButton("明细…")
        self.btn_detail.setToolTip("查看每张图稿的放置坐标与尺寸")
        self.btn_detail.setEnabled(False)
        self.btn_detail.clicked.connect(self.show_detail)
        zoom_row.addWidget(self.btn_detail)
        card_layout.addLayout(zoom_row)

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
        splitter.setSizes([600, 900, 350])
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
    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择批次文件夹", self._last_dir,
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not folder:
            return
        self._last_dir = folder
        self.load_folder(folder)

    def load_folder(self, folder: str):
        try:
            scan = scan_folder(Path(folder))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "读取失败", str(exc))
            return
        self._load_scan(scan, str(scan.folder))

    def choose_files(self):
        """手动挑选一个或几个图稿文件（Ctrl+A 可全选当前文件夹内的图稿）。"""
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择图稿文件（可多选，Ctrl+A 全选）", self._last_dir,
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
        unique: List[Path] = []
        seen = set()
        for path in valid:
            key = path.resolve()
            if key not in seen:
                seen.add(key)
                unique.append(key)
        unique.sort(key=lambda p: natural_key(p.name))
        self._last_dir = str(unique[0].parent)

        scan = scan_files(unique, label="手动选择", source="来自手动选择")
        if skipped:
            scan.warnings.append("已忽略 %d 个非 JPG/PNG 文件。" % skipped)
        if not scan.items:
            QMessageBox.warning(self, "读取失败",
                                "所选图稿都无法读取，详见提示信息。")
            return
        dirs = {p.parent for p in unique}
        if len(dirs) == 1:
            label = "%s（手动选择 %d 张）" % (next(iter(dirs)), len(scan.items))
        else:
            label = "手动选择 %d 张（来自 %d 个文件夹）" % (len(scan.items), len(dirs))
        self._load_scan(scan, label)

    def _load_scan(self, scan: ScanResult, path_label: str):
        self.scan_result = scan
        self.layout_result = None
        self.export_result = None
        self._pending_fillers = []
        self._fillers_use_tail = False
        self.canvas.set_layout(None)
        self.btn_select_printed.setChecked(False)
        self.btn_select_printed.setEnabled(False)
        self.btn_export.setEnabled(False)
        self.btn_open_rest.setEnabled(False)
        self.btn_detail.setEnabled(False)
        self.btn_fill.setEnabled(False)
        self.btn_remove_fill.setEnabled(False)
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
        """刷新左侧图稿清单；补图按文件聚合成一行，数量列显示该文件排入张数。"""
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

        # 行数据：原图逐张一行；补图按文件聚合一行（label/indices/路径/尺寸/规格/数量）
        rows = []
        for it in originals:
            rows.append((str(it.index), [it.index], it.path, it.filename,
                         "%.1f×%.1f" % (it.actual_w_cm * 10, it.actual_h_cm * 10),
                         it.named_text, 1, False, it.excluded))
        for group in filler_groups.values():
            first = group[0]
            indices = [i.index for i in group]
            lo, hi = min(indices), max(indices)
            label = str(lo) if lo == hi else "%d~%d" % (lo, hi)
            rows.append((label, indices, first.path, first.filename,
                         "%.1f×%.1f" % (first.actual_w_cm * 10, first.actual_h_cm * 10),
                         first.named_text, len(group), True, False))

        table = self.art_table
        table.setRowCount(len(rows))
        packed_n = unplaced_n = excluded_n = filler_packed_n = filler_total_n = 0
        for row, (label, indices, path, filename, size_text, named_text,
                  qty, is_filler, excluded) in enumerate(rows):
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
                excluded_n += 1
            elif packed_counter.get(indices[0], 0) > 0:
                status, color = "已排入", "#1e7d32"
                packed_n += 1
            else:
                status, color = "未排入", "#c0392b"
                unplaced_n += 1
            values = [label, filename, size_text, named_text, str(qty), status]
            for col, val in enumerate(values):
                cell = QTableWidgetItem(val)
                if col == 0:
                    cell.setData(Qt.UserRole, indices[0])
                    cell.setData(Qt.UserRole + 1, is_filler)
                    cell.setData(Qt.UserRole + 2, indices)
                if col == 1:
                    cell.setToolTip(str(path))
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

    def _on_art_double_clicked(self, row: int, col: int):
        """双击图稿清单：数量列修改补图数量；其它列删除（补图移除该组，原图移出批次）。"""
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
        if QMessageBox.question(
                self, "移除图稿",
                "从当前批次移除图稿「%s」？\n"
                "原文件不会删除；移除后需要重新排版。" % item.filename,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        # 保留已上传的补图，重新排版后自动重新插入。
        saved_fillers = []
        if layout is not None and layout.filler_indices:
            filler_ids = set(layout.filler_indices)
            saved_fillers = [i for i in layout.items if i.index in filler_ids]
        remaining = [i for i in scan.items if i.index != index]
        new_scan = ScanResult(scan.folder, remaining, None,
                              "已从图稿清单移除 1 张", list(scan.warnings))
        self._load_scan(new_scan, self.edit_path.text() + "（已移除 1 张）")
        self._pending_fillers = saved_fillers
        self.lbl_status.setText(
            "已移除「%s」，剩余 %d 张；点击「开始排版」重新排版%s"
            % (item.filename, len(remaining),
               "（补图会自动重新插入）" if saved_fillers else ""))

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

    def open_skeleton_patterns(self):
        SkeletonPatternDialog(self).exec_()

    # ---------------- 排版 ----------------
    def start_layout(self):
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

        # 重新排版时保留已上传的补图，排版完成后自动重新插入（补图只填空档，不参与重排）。
        self._pending_fillers = []
        if self.layout_result is not None and self.layout_result.filler_indices:
            filler_ids = set(self.layout_result.filler_indices)
            self._pending_fillers = [i for i in self.layout_result.items
                                     if i.index in filler_ids]

        width = float(self.combo_width.currentText().split()[0]) / 10.0
        length = self.spin_length.value() / 10.0
        gap = self.spin_gap.value() / 10.0
        budget_text = self.combo_budget.currentText()
        continuous = budget_text == "自动搜索"
        budget = 0.0 if budget_text == "关闭" else (3.0 if continuous else float(budget_text.split()[0]))

        # 图序固定为扫描顺序（文件名序）：实测长边/短边降序对整体利用率没有
        # 优势（三种排序差异 <0.6 个百分点），已移除该选项。
        self._set_busy(True, "正在排版…")
        self._populate_art_table(None)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        page_mode = self.combo_mode.currentText() == "多页"
        if continuous:
            # 自动搜索：进程级并行跑文件名序 + 长边降序，墙钟≈单次，取较优者。
            self.layout_worker = ParallelLayoutWorker(
                self.scan_result, width, length, gap,
                single_roll=not page_mode, page_mode=page_mode,
                cpsat_cutting=self.chk_cpsat.isChecked())
        else:
            self.layout_worker = LayoutWorker(self.scan_result, width, length, gap, budget,
                                              single_roll=not page_mode, continuous=continuous,
                                              page_mode=page_mode,
                                              cpsat_cutting=self.chk_cpsat.isChecked())
        self.btn_stop_layout.setVisible(continuous)
        self.btn_stop_layout.setEnabled(True)
        self.layout_worker.progress.connect(self.lbl_status.setText)
        self.layout_worker.done.connect(self._on_layout_worker_done)
        self.layout_worker.failed.connect(self._layout_failed)
        self.layout_worker.start()

    def stop_layout(self):
        if self.layout_worker is not None and self.layout_worker.isRunning():
            self.layout_worker.stop_event.set()
            self.btn_stop_layout.setEnabled(False)
            self.lbl_status.setText('正在完成当前轮，随后采用最佳方案…')

    def _on_layout_worker_done(self, layout: LayoutResult):
        """排版线程完成后，把之前上传的补图重新填回卷内空档。"""
        fillers = self._pending_fillers
        self._pending_fillers = []
        if not fillers:
            self._layout_done(layout)
            return
        next_index = max((i.index for i in layout.items), default=0) + 1
        for offset, item in enumerate(fillers):
            item.index = next_index + offset
        result = add_fillers(layout, fillers, allow_tail=self._fillers_use_tail)
        self._layout_done(result)
        self.lbl_status.setText(
            "排版完成，已重新插入补图 %d/%d 张（卷内空档优先，原图位置未变）"
            % (result.filler_packed_count, len(fillers)))

    def _layout_done(self, layout: LayoutResult, post_checks: bool = True):
        self.btn_stop_layout.setVisible(False)
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.layout_result = layout
        self.export_result = None
        self.canvas.set_layout(layout)
        self.btn_select_printed.setChecked(False)
        self.btn_select_printed.setEnabled(bool(layout.packed_count))
        self.btn_export.setEnabled(True)
        self.btn_open_rest.setEnabled(
            layout.single_roll and not layout.page_mode
            and bool(layout.unplaced_originals))
        self.btn_detail.setEnabled(True)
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
        total_util = layout.overall_utilization * 100
        if layout.page_mode:
            # 每页利用率与未排数量已在右侧「排版结果」面板展示，顶部只显示整体利用率
            self.lbl_layout_stat.setText("共 %d 页　利用率 %.1f%%　%.1f 秒　试排 %d 种" % (
                len(layout.rolls), total_util, layout.elapsed_sec, layout.search_trials))
        elif layout.single_roll:
            self.lbl_layout_stat.setText(
                "单页模式　本页 %d 张　用布 %.0f mm　利用率 %.1f%%　%.1f 秒"
                % (layout.packed_count, layout.total_used_length_cm * 10.0,
                   total_util, layout.elapsed_sec))
        else:
            self.lbl_layout_stat.setText(
                "共 %d 卷　实际用布 %.0f mm　利用率 %.1f%%　%.1f 秒　试排 %d 种"
                % (len(layout.rolls), layout.total_used_length_cm * 10.0,
                   total_util, layout.elapsed_sec, layout.search_trials))
        if layout.page_mode:
            self.lbl_status.setText("排版完成：共 %d 页，%d 张已排入，%d 张未排入（可直接导出 TIFF，每页一个文件）"
                                    % (len(layout.rolls), layout.packed_count, len(layout.unplaced)))
        else:
            self.lbl_status.setText("排版完成：%d 张已排入，%d 张未排入"
                                    % (layout.packed_count, len(layout.unplaced)))
        self._update_info_after_layout(layout)
        if post_checks:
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
        self._pending_fillers = []
        self.btn_stop_layout.setVisible(False)
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.lbl_status.setText("排版失败")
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

        if layout.count_mismatch:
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
        box.exec_()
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
        qty_dlg = FillerQuantityDialog(items, self)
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

    # ---------------- 剩余图稿接续 ----------------
    def open_remaining_window(self):
        """把单页未排入图稿带入独立新窗口，继承参数并自动继续排版。"""
        layout = self.layout_result
        if (layout is None or layout.page_mode or not layout.single_roll
                or not layout.unplaced_originals):
            return None
        if ((self.layout_worker is not None and self.layout_worker.isRunning())
                or (self.export_worker is not None and self.export_worker.isRunning())):
            return None

        paths = [item.path for item in layout.unplaced_originals]
        scan = scan_files(paths, label="剩余图稿", source="来自上一窗口的单页未排入图稿")
        if not scan.items:
            QMessageBox.warning(
                self, "无法接续排版",
                "未排入图稿都无法读取，请检查原图是否被移动、删除或损坏。")
            return None

        win = self.open_new_window()
        win.combo_width.setCurrentText(self.combo_width.currentText())
        win.spin_length.setValue(self.spin_length.value())
        win.spin_gap.setValue(self.spin_gap.value())
        win.combo_budget.setCurrentText(self.combo_budget.currentText())
        win.combo_comp.setCurrentText(self.combo_comp.currentText())
        win.combo_mode.setCurrentText("单页")
        win.chk_cpsat.setChecked(self.chk_cpsat.isChecked())
        win._last_dir = str(scan.items[0].path.parent)
        win._load_scan(scan, "%s（上一窗口未排入 %d 张）" % (scan.folder, len(scan.items)))
        if scan.warnings:
            QMessageBox.warning(win, "部分图稿未载入", "\n".join(scan.warnings))
        win.start_layout()
        return win

    # ---------------- 导出 ----------------
    def export_tiff(self):
        if self.layout_result is None:
            QMessageBox.information(self, "提示", "请先完成排版。")
            return
        if self.export_worker is not None and self.export_worker.isRunning():
            return

        default_dir = self._default_output_dir()
        default_path = default_dir / ("%s_排版.tif" % self.scan_result.folder.name)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 150dpi TIFF", str(default_path), "TIFF 图像 (*.tif *.tiff)")
        if not path:
            return
        out_base = Path(path)
        if out_base.suffix.lower() not in (".tif", ".tiff"):
            out_base = out_base.with_suffix(".tif")
        stem = out_base.with_suffix("")
        existing = list(stem.parent.glob(stem.name + "_卷*段.tif"))
        existing += list(stem.parent.glob(stem.name + "_第*页-第*段.tif"))
        if out_base.exists() or existing:
            ret = QMessageBox.question(
                self, "确认覆盖",
                "目标位置已存在同名导出文件（可能包含分段文件），继续将覆盖它们。\n是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                return
            for p in existing:
                try:
                    p.unlink()
                except OSError:
                    pass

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
        self.select_hint.setText(
            '框选模式：拖动鼠标框选多张图稿；单击切换单张；'
            '按住 Ctrl/Shift 拖动可取消选择　已选 %d 张' % len(self.canvas.selected_printed))
        self.select_hint.adjustSize()

    def _printed_selection_changed(self, count: int):
        self.btn_remove_printed.setText('删除图稿（%d）' % count)
        self.btn_remove_printed.setEnabled(bool(count) and self.canvas.select_printed_mode)
        if self.canvas.select_printed_mode:
            self._update_select_hint()
        if count and self.canvas.select_printed_mode:
            self.lbl_status.setText(
                '已选择 %d 张已打印图稿；可继续框选，或点击「删除图稿」。' % count)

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
        self.btn_select_printed.setEnabled(not busy and self.layout_result is not None and bool(self.layout_result.packed_count))
        if busy:
            self.btn_select_printed.setChecked(False)
        self.btn_export.setEnabled((not busy) and self.layout_result is not None)
        self.btn_open_rest.setEnabled(
            (not busy) and self.layout_result is not None
            and self.layout_result.single_roll and not self.layout_result.page_mode
            and bool(self.layout_result.unplaced_originals))
        self.btn_new.setEnabled(True)
        self.combo_width.setEnabled(not busy)
        self.spin_length.setEnabled(not busy)
        self.spin_gap.setEnabled(not busy)
        self.combo_mode.setEnabled(not busy)
        self.combo_budget.setEnabled(not busy)
        self.combo_comp.setEnabled(not busy)
        if status:
            self.lbl_status.setText(status)

    def _fit_preview(self):
        if not self.layout_result or not self.layout_result.rolls:
            return
        vp = self.scroll.viewport()
        self.canvas.set_scale(self.canvas.fit_scale(max(400, vp.width() - 24),
                                                   max(300, vp.height() - 24)))
        # 自动跳到卷首，让视图正好只显示实际用布的那一段
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def show_detail(self):
        if self.layout_result is None:
            return
        DetailDialog(self.layout_result, self).exec_()

    def open_new_window(self):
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
        if self.layout_worker is not None and self.layout_worker.isRunning():
            self.layout_worker.stop_event.set()
            self.lbl_status.setText('正在完成当前轮并停止排版，请稍后关闭窗口。')
            event.ignore()
            return
        self.canvas.shutdown()
        if self in _WINDOWS:
            _WINDOWS.remove(self)
        event.accept()
