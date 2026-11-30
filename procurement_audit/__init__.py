"""采购筛选串迁移审计：旧词法（含混）与新词法（显式优先级）的等价性核验。"""

from .domain import Domain
from .grammar import build_ambiguous_parser, build_canonical_parser, parse_canonical
from .audit import AuditReport, Interpretation, audit_condition
from .ambiguity import interpretations_of

__all__ = [
    "Domain",
    "AuditReport",
    "Interpretation",
    "audit_condition",
    "interpretations_of",
    "build_ambiguous_parser",
    "build_canonical_parser",
    "parse_canonical",
]
