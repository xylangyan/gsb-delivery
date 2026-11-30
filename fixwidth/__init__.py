"""Public package interface for fixed-width parsing helpers."""

from .fixwidth import read_file_format, parse_file, parse_lines, DictReader
from .converters import register_type
from .audit import (
    audit,
    audit_bytes,
    audit_file,
    audit_records,
    audit_window,
    reconcile,
    reconcile_bytes,
    reconcile_records,
    verify_records,
    AuditFailure,
    AuditResult,
    AuditedRecord,
    RecordCandidate,
)

__all__ = [
    'read_file_format',
    'parse_file',
    'parse_lines',
    'DictReader',
    'register_type',
    'audit',
    'audit_bytes',
    'audit_file',
    'audit_records',
    'audit_window',
    'reconcile',
    'reconcile_bytes',
    'reconcile_records',
    'verify_records',
    'AuditFailure',
    'AuditResult',
    'AuditedRecord',
    'RecordCandidate',
]
