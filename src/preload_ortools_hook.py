"""PyInstaller 启动时须先于其 Qt 运行钩子加载求解器原生库。"""
try:
    from ortools.sat.python import cp_model  # noqa: F401
except ImportError:
    pass
