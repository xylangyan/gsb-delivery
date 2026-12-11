"""Offline FIX tape reconstruction for GSB1109-PERSONAL-62485.

The package models sealed tape boundaries, gap fragments with independent
occurrence numbers, sign-slip permits, and the constraint solving needed to
decide which occurrence fills each gap.  It uses the installed ``simplefix``
reader as the legacy FIX read-back interface.
"""

from .core import (
    Case,
    Piece,
    Slot,
    build_case,
    solve_assignments,
    analyze_canonical_case,
    fix_checksum,
    verify_fix_checksum,
    parse_with_legacy_reader,
    scan_checksum_candidates,
    demonstrate_embedded_decoy,
    segment_by_offsets,
    CANONICAL_CASE_PATH,
)

__all__ = [
    "Case",
    "Piece",
    "Slot",
    "build_case",
    "solve_assignments",
    "analyze_canonical_case",
    "fix_checksum",
    "verify_fix_checksum",
    "parse_with_legacy_reader",
    "scan_checksum_candidates",
    "demonstrate_embedded_decoy",
    "segment_by_offsets",
    "CANONICAL_CASE_PATH",
]
