"""
pyexcel_xlsx.validation
~~~~~~~~~~~~~~~~~~~~~~~

Compatibility alias for :mod:`pyexcel_xlsx.intake`.
"""

from .intake import (
    STATUS_ACCEPTED,
    STATUS_NEEDS_REVIEW,
    STATUS_REJECTED,
    Declaration,
    Feedback,
    IntakeReport,
    RuleSource,
    SkippedRow,
    Status,
    check_data_validations,
    check_intake,
    check_list_validations,
    check_workbook_intake,
    intake_check,
    intake_report,
    report_intake,
    validate_data_validations,
    validate_intake,
    validate_list_validations,
)

__all__ = [
    "STATUS_ACCEPTED",
    "STATUS_REJECTED",
    "STATUS_NEEDS_REVIEW",
    "Status",
    "Feedback",
    "RuleSource",
    "Declaration",
    "SkippedRow",
    "IntakeReport",
    "check_intake",
    "validate_intake",
    "intake_check",
    "check_workbook_intake",
    "check_list_validations",
    "validate_list_validations",
    "check_data_validations",
    "validate_data_validations",
    "intake_report",
    "report_intake",
]
