"""CoNLL-U spot-check assembly toolkit.

Builds per-reader CoNLL-U products from ordered review-sheet selections while
keeping document/paragraph scope markers minimal and fully attributable.
"""

from .builder import build_product, plan_position, render_product
from .handoff import HandoffSession, HandoffHalted, PrefixSignature, RevisionResult
from .ledger import attribution_index, markers_from_unselected_sentences, write_ledger
from .model import (
    HandoffHalted as ModelHandoffHalted,
    MarkerKey,
    MarkerAction,
    PendingIssue,
    SelectionItem,
    SourceSentence,
    ScopeMarker,
    ScopeState,
    SpotCheckError,
    UnresolvedRef,
    ProductBuild,
)
from .source import (
    SourceArchive,
    IndexedSource,
    build_or_load_cache,
    parse_source_text,
    query_cached_sentence,
)
from .verify import replay_scope_stream, verify_build, verify_product_text

__version__ = "1.0.0"

__all__ = [
    "build_product",
    "plan_position",
    "render_product",
    "HandoffSession",
    "HandoffHalted",
    "PrefixSignature",
    "RevisionResult",
    "write_ledger",
    "markers_from_unselected_sentences",
    "attribution_index",
    "MarkerKey",
    "MarkerAction",
    "PendingIssue",
    "SelectionItem",
    "SourceArchive",
    "IndexedSource",
    "SourceSentence",
    "ScopeMarker",
    "ScopeState",
    "SpotCheckError",
    "UnresolvedRef",
    "ProductBuild",
    "parse_source_text",
    "build_or_load_cache",
    "query_cached_sentence",
    "replay_scope_stream",
    "verify_build",
    "verify_product_text",
    "__version__",
]
