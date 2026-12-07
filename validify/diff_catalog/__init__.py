"""Tiny catalog sample for the offline differential validation entry point.

The XML files in this package form the controlled comparison scenario described in
GSB1109-PERSONAL-60171. Run the end-to-end demonstration with::

    python -m validify.diff_catalog.demo
"""

from pathlib import Path

from validify.diff_catalog.catalog_rules import (
    CATALOG_NAMESPACE,
    LEGACY_NAMESPACE,
    CATALOG_BATCH_TAG,
    BRANCH_TAG,
    CATALOG_ITEM_TAG,
    TITLE_TAG,
    LEGACY_CATALOG_ITEM_TAG,
    REGISTRATION_ATTRIBUTE,
    ITEM_A_REGISTRATION,
    ITEM_B_REGISTRATION,
    ITEM_NS_MOVE_REGISTRATION,
    BRANCH_JIA_REGISTRATION,
    BRANCH_YI_REGISTRATION,
    RULE_ID_MAX_ONE_ITEM_PER_BRANCH,
    RULE_ID_BRANCH_STATUS_ENUM,
    CATALOG_XMLNS_DEF,
    build_catalog_rules,
)

SAMPLE_DIR = Path(__file__).resolve().parent

VERSION_FILES = {
    "v0": SAMPLE_DIR / "catalog_v0.xml",
    "v1": SAMPLE_DIR / "catalog_v1.xml",
    "v2": SAMPLE_DIR / "catalog_v2.xml",
    "v3": SAMPLE_DIR / "catalog_v3.xml",
    "v4_content": SAMPLE_DIR / "catalog_v4_content.xml",
    "ns_before": SAMPLE_DIR / "catalog_ns_before.xml",
    "ns_after": SAMPLE_DIR / "catalog_ns_after.xml",
}

__all__ = [
    "SAMPLE_DIR",
    "VERSION_FILES",
    "CATALOG_NAMESPACE",
    "LEGACY_NAMESPACE",
    "CATALOG_BATCH_TAG",
    "BRANCH_TAG",
    "CATALOG_ITEM_TAG",
    "TITLE_TAG",
    "LEGACY_CATALOG_ITEM_TAG",
    "REGISTRATION_ATTRIBUTE",
    "ITEM_A_REGISTRATION",
    "ITEM_B_REGISTRATION",
    "ITEM_NS_MOVE_REGISTRATION",
    "BRANCH_JIA_REGISTRATION",
    "BRANCH_YI_REGISTRATION",
    "RULE_ID_MAX_ONE_ITEM_PER_BRANCH",
    "RULE_ID_BRANCH_STATUS_ENUM",
    "CATALOG_XMLNS_DEF",
    "build_catalog_rules",
]
