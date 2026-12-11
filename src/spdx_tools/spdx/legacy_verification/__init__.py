# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Reconciliation of legacy SPDX Tag-Value package verification codes.

The old Tag-Value dialect separated excluded paths with spaces. Because a path
may itself contain spaces, such a line can be ambiguous. This package keeps the
legacy line, enumerates every legal split, verifies splits against the trusted
package verification code, and applies signed revisions and cross-package
same-original evidence before a supplement is written.
"""

from spdx_tools.spdx.legacy_verification.model import (
    AmbiguityCause,
    ExclusionInterpretation,
    PackageFile,
    PackageRevision,
    ParticipationConflict,
    PathReport,
    PathStatus,
    ReconciliationResult,
    ReconciliationStatus,
    Resolution,
    SameOriginal,
)
from spdx_tools.spdx.legacy_verification.exclusions import (
    code_matches,
    enumerate_exclusion_splits,
    exclusion_text_from_raw_line,
    interpretations_for_revision,
    parse_exclusion_interpretations,
    parse_legacy_exclusion_line,
    split_exclusion_text,
    verification_code_for_files,
    verification_code_for_hashes,
)
from spdx_tools.spdx.legacy_verification.reconcile import (
    reconcile_incremental,
    reconcile_packages,
    reconcile_revisions,
)
from spdx_tools.spdx.legacy_verification.document import (
    build_spdx_document,
    supplement_document,
    write_supplement,
)
from spdx_tools.spdx.legacy_verification.ticket import (
    creation_info_from_dict,
    load_ticket,
    reconcile_ticket,
    revision_from_document,
)

__all__ = [
    "AmbiguityCause",
    "ExclusionInterpretation",
    "PackageFile",
    "PackageRevision",
    "ParticipationConflict",
    "PathReport",
    "PathStatus",
    "ReconciliationResult",
    "ReconciliationStatus",
    "Resolution",
    "SameOriginal",
    "build_spdx_document",
    "code_matches",
    "creation_info_from_dict",
    "enumerate_exclusion_splits",
    "exclusion_text_from_raw_line",
    "interpretations_for_revision",
    "load_ticket",
    "parse_exclusion_interpretations",
    "parse_legacy_exclusion_line",
    "reconcile_incremental",
    "reconcile_packages",
    "reconcile_revisions",
    "reconcile_ticket",
    "revision_from_document",
    "split_exclusion_text",
    "supplement_document",
    "verification_code_for_files",
    "verification_code_for_hashes",
    "write_supplement",
]
