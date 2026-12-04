"""Shared-PGN redaction optimizer for the GSB1109-PERSONAL-60007 replay task.

The package is deliberately data-driven: the two sign-off slips (tickets) and
the approval/fee sheet are loaded as JSON, so the exact frozen instance can be
solved without touching this code.  The two export strings are always produced
by the installed ``pgn_read`` library (the mandated native entry point); the
optimizer parses the original PGN once and re-renders the library export
routines from substituted token lists, so no candidate permutation triggers a
fresh full parse of the game.
"""

from .engine import (
    CheckResult,
    Instance,
    Solution,
    build_shared_pgn,
    evaluate_assignment,
    index_occurrences,
    load_instance,
    locate_fragment,
    parse_pgn_text,
    render_exports,
    solve,
    verify_deliverable,
)

__all__ = [
    "CheckResult",
    "Instance",
    "Solution",
    "build_shared_pgn",
    "evaluate_assignment",
    "index_occurrences",
    "load_instance",
    "locate_fragment",
    "parse_pgn_text",
    "render_exports",
    "solve",
    "verify_deliverable",
]
