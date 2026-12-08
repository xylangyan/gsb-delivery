from .json_repair import from_file, load, loads, repair_json
from .utils.constants import JSONReturnType

__all__ = [
    "JSONReturnType",
    "audit_file",
    "audit_text",
    "exact_loads",
    "from_file",
    "load",
    "loads",
    "query_ledger",
    "repair_json",
    "scan_text_occurrences",
]

_AUDIT_EXPORTS = {
    "audit_file": ("json_repair.audit", "audit_file"),
    "audit_text": ("json_repair.audit", "audit_text"),
    "exact_loads": ("json_repair.audit", "exact_loads"),
    "query_ledger": ("json_repair.audit", "query_ledger"),
    "scan_text_occurrences": ("json_repair.audit", "scan_text_occurrences"),
}


def __getattr__(name: str):
    if name in _AUDIT_EXPORTS:
        module_name, attribute = _AUDIT_EXPORTS[name]
        module = __import__(module_name, fromlist=[attribute])
        return getattr(module, attribute)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
