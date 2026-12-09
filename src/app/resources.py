# -*- coding: utf-8 -*-
"""程序静态资源（图标等）路径定位，兼容源码运行与 PyInstaller 打包。"""
from __future__ import annotations

import sys
from pathlib import Path


def asset_path(*parts: str) -> Path:
    """返回 src/assets 目录下资源文件的绝对路径。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parent.parent
    return base.joinpath("assets", *parts)
