# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = []
hiddenimports += collect_submodules('imagecodecs')


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[('F:/AutoLayoutOffline/src/.venv/Lib/site-packages/ortools/.libs/*.dll', 'ortools/.libs')],
    datas=[
        ('F:/AutoLayoutOffline/src/assets/icons/SmartPrintLayout.ico', 'assets/icons'),
        ('F:/AutoLayoutOffline/src/assets/icons/SmartPrintLayout.png', 'assets/icons'),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['preload_ortools_hook.py'],
    excludes=['tkinter', 'matplotlib', 'pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AutoLayoutTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon='F:/AutoLayoutOffline/src/assets/icons/SmartPrintLayout.ico',
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='AutoLayoutTool',
)
