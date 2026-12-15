"""Mirror the Windows application startup order for native libraries."""
try:
    from ortools.sat.python import cp_model as _preload_cp_model  # noqa: F401
except ImportError:
    _preload_cp_model = None
