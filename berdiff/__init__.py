"""berdiff: byte-accurate, exact-value BER segment comparison workbench."""

from .ber import (
    BERError,
    Tag,
    TLV,
    RealValue,
    ExactReal,
    SpecialReal,
    decode_integer,
    decode_real,
    decode_octet_string_payload,
    parse_tlv_tree,
    parse_tlv,
    iter_tlv_headers,
    tlv_path,
    tag_token,
)
from .manifest import (
    StructureManifest,
    ManifestNode,
    PackageLayout,
    load_manifest,
    discover_package,
    normalize_type,
    resolve_path,
)
from .scopes import (
    ApprovalSet,
    QueryScope,
    Interval,
    coalesce_intervals,
    load_approval_set,
    dedup_slice_changes,
)
from .diff import (
    SegmentRecord,
    SourceRef,
    ValueSnapshot,
    LoadedVolume,
    load_volume,
    pair_known_records,
    enumerate_unknown_extensions,
    apply_scope_admission,
    audit_legacy_output,
    build_report_dict,
    CLASS_BUSINESS_EQUAL,
    CLASS_ENCODING_CHANGED,
    CLASS_VALUE_CHANGED,
    CLASS_UNKNOWN_UNVERIFIED,
    CLASS_UNCHANGED,
    CLASS_OUT_OF_SCOPE,
)
from .sliceio import ByteSource, FileSource, MemorySource, SliceAccounting
from .slicewalk import resolve_path_sliced, extract_intervals
from .report import write_reports, verify_report, render_markdown
from .demo import build_demo_package

__version__ = "1.0.0"

__all__ = [
    "BERError", "Tag", "TLV", "RealValue", "ExactReal", "SpecialReal",
    "decode_integer", "decode_real", "decode_octet_string_payload",
    "parse_tlv_tree", "parse_tlv", "iter_tlv_headers", "tlv_path", "tag_token",
    "StructureManifest", "ManifestNode", "PackageLayout", "load_manifest",
    "discover_package", "normalize_type", "resolve_path",
    "ApprovalSet", "QueryScope", "Interval", "coalesce_intervals",
    "load_approval_set", "dedup_slice_changes",
    "SegmentRecord", "SourceRef", "ValueSnapshot", "LoadedVolume", "load_volume",
    "pair_known_records", "enumerate_unknown_extensions",
    "apply_scope_admission", "audit_legacy_output", "build_report_dict",
    "CLASS_BUSINESS_EQUAL", "CLASS_ENCODING_CHANGED", "CLASS_VALUE_CHANGED",
    "CLASS_UNKNOWN_UNVERIFIED", "CLASS_UNCHANGED", "CLASS_OUT_OF_SCOPE",
    "ByteSource", "FileSource", "MemorySource", "SliceAccounting",
    "resolve_path_sliced", "extract_intervals",
    "write_reports", "verify_report", "render_markdown",
    "build_demo_package", "__version__",
]
