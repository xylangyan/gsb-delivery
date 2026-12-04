from .data_generator import DataGenerator
from .knee_locator import KneeLocator
from .shape_detector import find_shape
from ._version import __version__

_LAZY_SHORT_TABLE = {
    "AUTO_EXPECTED",
    "ShortTableError",
    "ShortTableResult",
    "Station",
    "StationComparison",
    "exhaustive_short_table",
    "select_short_table",
    "select_short_table_from_points",
    "verify_short_table",
}


def __getattr__(name):
    if name in _LAZY_SHORT_TABLE:
        from importlib import import_module

        value = getattr(import_module(".short_table", __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(list(globals()) + list(_LAZY_SHORT_TABLE))
