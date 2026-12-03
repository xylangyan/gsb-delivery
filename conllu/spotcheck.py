"""Compatibility re-export of the spot-check toolkit as ``conllu.spotcheck``.

The implementation lives in the top-level ``spotcheck`` package next to this
repository.  This shim makes the same API available through the installed
``conllu`` package regardless of the current working directory.
"""

from __future__ import annotations

import sys
from pathlib import Path

_WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

from spotcheck import (  # noqa: E402,F401
    HandoffHalted,
    HandoffSession,
    MarkerAction,
    MarkerKey,
    PendingIssue,
    PrefixSignature,
    ProductBuild,
    RevisionResult,
    SelectionItem,
    SourceArchive,
    ScopeMarker,
    ScopeState,
    SpotCheckError,
    UnresolvedRef,
    attribution_index,
    build_or_load_cache,
    build_product,
    markers_from_unselected_sentences,
    parse_source_text,
    query_cached_sentence,
    replay_scope_stream,
    verify_build,
    verify_product_text,
    write_ledger,
)
