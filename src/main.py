# -*- coding: utf-8 -*-
"""图稿自动智能排版 - 程序入口。"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# Windows 上先加载 OR-Tools 的原生库，避免 Qt 先加载同名依赖导致求解时崩溃。
# 求解器缺失时其他排版策略仍可使用。
try:
    from ortools.sat.python import cp_model as _preload_cp_model  # noqa: F401
except ImportError:
    _preload_cp_model = None

from PIL import Image

# 允许读取超大像素图稿（如 200cm 长图）
Image.MAX_IMAGE_PIXELS = None

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtWidgets import QApplication, QMessageBox

from app.resources import asset_path
from app.ui import MainWindow


def _install_excepthook():
    def hook(exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log = Path(os.environ.get("TEMP", str(Path.home()))) / "AutoLayoutTool_crash.log"
        try:
            log.write_text(text, encoding="utf-8")
        except OSError:
            pass
        try:
            QMessageBox.critical(None, "程序错误",
                                 "程序遇到未处理的错误，已记录日志：\n%s\n\n%s"
                                 % (log, text[-1500:]))
        except Exception:  # noqa: BLE001
            pass
    sys.excepthook = hook


def main() -> int:
    if "--selftest" in sys.argv:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:  # noqa: BLE001
        pass

    app = QApplication(sys.argv)
    app.setApplicationName("图稿自动智能排版")
    app.setOrganizationName("AutoLayoutTool")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    icon = QIcon(str(asset_path("icons", "SmartPrintLayout.ico")))
    if not icon.isNull():
        app.setWindowIcon(icon)
    _install_excepthook()

    if "--selftest" in sys.argv:
        import tempfile

        import numpy as np
        import tifffile

        from app.naming import parse_size_from_name
        assert parse_size_from_name("x-50x60-123")[0] == 50.0
        assert parse_size_from_name("x-直径90-1")[0] == 90.0

        # 验证 TIFF 压缩写读链路（打包后 imagecodecs 是否可用）
        arr = (np.arange(512 * 512 * 3, dtype=np.uint32) % 256).astype(np.uint8)
        arr = arr.reshape(512, 512, 3)
        probe = Path(tempfile.gettempdir()) / "autolayouttool_selftest.tif"
        tifffile.imwrite(probe, arr, compression="lzw", photometric="rgb",
                         resolution=(150, 150), resolutionunit="INCH")
        with tifffile.TiffFile(probe) as t:
            assert t.pages[0].compression == 5, t.pages[0].compression
            assert (t.asarray() == arr).all()
        probe.unlink()

        # 验证整体组合求解器及其原生依赖在打包程序中可用。
        from ortools.sat.python import cp_model
        model = cp_model.CpModel()
        check = model.NewBoolVar("selftest")
        model.Add(check == 1)
        solver = cp_model.CpSolver()
        assert solver.Solve(model) == cp_model.OPTIMAL

        win1 = MainWindow()
        win2 = MainWindow()
        win1.show()
        win2.show()
        app.processEvents()
        win1.close()
        win2.close()
        return 0

    win = MainWindow()
    win.show()
    return app.exec_()


if __name__ == "__main__":
    # 并行双挖用 spawn 子进程；PyInstaller 打包后必须调用，否则子进程会重复启动界面。
    import multiprocessing as mp
    mp.freeze_support()
    sys.exit(main())
