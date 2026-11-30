from fingerprints.reconcile import BLOCKED as BLOCKED
from fingerprints.reconcile import Decision as Decision
from fingerprints.reconcile import Destination as Destination
from fingerprints.reconcile import ParsedName as ParsedName
from fingerprints.reconcile import ReconcileResult as ReconcileResult
from fingerprints.reconcile import RegistryEntry as RegistryEntry
from fingerprints.reconcile import REVIEW as REVIEW
from fingerprints.reconcile import RosterRow as RosterRow
from fingerprints.reconcile import RowEvidence as RowEvidence
from fingerprints.reconcile import Solution as Solution
from fingerprints.reconcile import Template as Template
from fingerprints.reconcile import TemplateReading as TemplateReading
from fingerprints.reconcile import Token as Token
from fingerprints.reconcile import Violation as Violation
from fingerprints.reconcile import WRITE as WRITE
from fingerprints.reconcile import canonical_form as canonical_form
from fingerprints.reconcile import normalize_word as normalize_word
from fingerprints.reconcile import parse_name as parse_name
from fingerprints.reconcile import reconcile as reconcile
from fingerprints.reconcile import tokenize as tokenize

_RECONCILE_EXPORTS = [
    "reconcile",
    "parse_name",
    "tokenize",
    "normalize_word",
    "canonical_form",
    "Template",
    "TemplateReading",
    "RegistryEntry",
    "RosterRow",
    "ParsedName",
    "RowEvidence",
    "Solution",
    "Destination",
    "Violation",
    "Decision",
    "ReconcileResult",
    "Token",
    "WRITE",
    "REVIEW",
    "BLOCKED",
]

_FINGERPRINT_EXPORTS = [
    "fingerprint",
    "generate",
    "clean_entity_prefix",
    "clean_brackets",
    "clean_name_light",
    "clean_name_ascii",
    "remove_types",
    "replace_types",
]

try:
    from fingerprints.cleanup import clean_brackets as clean_brackets
    from fingerprints.cleanup import clean_entity_prefix as clean_entity_prefix
    from fingerprints.cleanup import clean_name_ascii as clean_name_ascii
    from fingerprints.cleanup import clean_name_light as clean_name_light
    from fingerprints.fingerprint import fingerprint as fingerprint
    from fingerprints.types import remove_types as remove_types
    from fingerprints.types import replace_types as replace_types

    generate = fingerprint
except ImportError:  # pragma: no cover - native deps are optional for reconcile
    _FINGERPRINT_EXPORTS = []

__all__ = _FINGERPRINT_EXPORTS + _RECONCILE_EXPORTS
