"""Compatibility alias module for :mod:`validify.differential`.

The offline differential entry point lives in :mod:`validify.differential`;
this module re-exports its public API so callers can use either
``validify.differential.validate_diff`` or ``validify.diff.validate_diff``.
"""

from validify.differential import (
    validate_diff,
    diff_validate,
    differential_validate,
    build_node_index,
    detect_changes,
    finding_key,
    positional_xpath,
    content_fingerprint,
    render_diff_report,
    load_rules_from_path,
    prepare_source,
    diff_findings,
    DEFAULT_REGISTRATION_ATTRIBUTE,
    MODE_FULL,
    MODE_INCREMENTAL,
)

__all__ = [
    "validate_diff",
    "diff_validate",
    "differential_validate",
    "build_node_index",
    "detect_changes",
    "finding_key",
    "positional_xpath",
    "content_fingerprint",
    "render_diff_report",
    "load_rules_from_path",
    "prepare_source",
    "diff_findings",
    "DEFAULT_REGISTRATION_ATTRIBUTE",
    "MODE_FULL",
    "MODE_INCREMENTAL",
]
