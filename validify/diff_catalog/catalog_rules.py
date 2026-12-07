"""Validation rules for the tiny catalog-batch differential sample.

The sample mirrors the duty-desk scenario from GSB1109-PERSONAL-60171:

* Each branch library (``branch``) may contain at most one catalog item of the
  library's own namespace type ``catalogItem`` (``max_occurence = 1``). The
  rule is evaluated by the real validify engine for *every* same-typed sibling,
  so adding a second item raises the excess hint on the old item as well as on
  the newcomer.
* A branch's ``catalog-status`` attribute must be ``open`` or ``closed``; the
  Jia branch carries ``under-review`` in the main timeline, producing one
  persistent attribute hint (message ``0012``).
* A same-local-name ``catalogItem`` coming from the legacy import namespace is a
  *different* complete element name (Clark notation ``{namespace}local``) and is
  not counted by the library rule until it is moved into the library namespace.

Every ruleset carries a stable ``rule_id`` so differential identity can refer to
the actual rule instead of localized message text or position.
"""

CATALOG_NAMESPACE = "https://catalog.example.gov/schema/catalog/1.0"
LEGACY_NAMESPACE = "https://import.example.org/ns/catalog-legacy"

CATALOG_BATCH_TAG = "{{{0}}}catalogBatch".format(CATALOG_NAMESPACE)
LIBRARY_TAG = "{{{0}}}library".format(CATALOG_NAMESPACE)
BRANCH_TAG = "{{{0}}}branch".format(CATALOG_NAMESPACE)
CATALOG_ITEM_TAG = "{{{0}}}catalogItem".format(CATALOG_NAMESPACE)
TITLE_TAG = "{{{0}}}title".format(CATALOG_NAMESPACE)
LEGACY_CATALOG_ITEM_TAG = "{{{0}}}catalogItem".format(LEGACY_NAMESPACE)
LEGACY_TITLE_TAG = "{{{0}}}title".format(LEGACY_NAMESPACE)

REGISTRATION_ATTRIBUTE = "reg-no"

BRANCH_JIA_REGISTRATION = "BR-JIA"
BRANCH_YI_REGISTRATION = "BR-YI"
ITEM_A_REGISTRATION = "CAT-A-2026-0001"
ITEM_B_REGISTRATION = "CAT-B-2026-0002"
ITEM_NS_MOVE_REGISTRATION = "CAT-NS-777"

RULE_ID_MAX_ONE_ITEM_PER_BRANCH = "R-CAT-ITEM-MAX-ONE-PER-BRANCH"
RULE_ID_BRANCH_STATUS_ENUM = "R-BRANCH-CATALOG-STATUS-ENUM"
RULE_ID_BATCH_ROOT = "R-CAT-BATCH-ROOT"
RULE_ID_TITLE_CONTENT = "R-CAT-TITLE-CONTENT"


def _permissive_ruleset(rule_id, optional_attributes=None, optional_subelements=None):
    """Build a ruleset that only carries explicitly declared checks."""

    return {
        "rule_id": rule_id,
        "element_content_optional": True,
        "element_children_optional": True,
        "optional_attributes": optional_attributes or [],
        "obligatory_attributes": [],
        "optional_subelements": optional_subelements or [],
        "obligatory_subelements": [],
        "max_occurence": None,
        "text_character_content_allowed": True,
        "tail_character_content_allowed": True,
        "allowed_values": [],
        "allowed_patterns": [],
        "allowed_datatypes": [],
        "attribute_def": [],
        "rule_conditions": [],
    }


def build_catalog_rules():
    """Return the library's real validation rules for the tiny catalog sample."""

    validation_rules = {}

    validation_rules["$root_element"] = [
        {"element_name": CATALOG_BATCH_TAG, "element_local_name": "catalogBatch"}
    ]

    validation_rules[CATALOG_BATCH_TAG] = [
        _permissive_ruleset(
            RULE_ID_BATCH_ROOT,
            optional_attributes=["batch-id", REGISTRATION_ATTRIBUTE],
            optional_subelements=[LIBRARY_TAG],
        )
    ]

    branch_ruleset = _permissive_ruleset(
        RULE_ID_BRANCH_STATUS_ENUM,
        optional_attributes=[REGISTRATION_ATTRIBUTE, "branch-code", "catalog-status", "name"],
        optional_subelements=[CATALOG_ITEM_TAG],
    )
    branch_ruleset["obligatory_attributes"] = ["catalog-status"]
    branch_ruleset["attribute_def"] = [
        {
            "attribute_name": "catalog-status",
            "allowed_values": ["open", "closed"],
            "allowed_patterns": [],
        }
    ]
    validation_rules[BRANCH_TAG] = [branch_ruleset]

    item_ruleset = _permissive_ruleset(
        RULE_ID_MAX_ONE_ITEM_PER_BRANCH,
        optional_attributes=[REGISTRATION_ATTRIBUTE, "item-kind", "shelf-mark"],
        optional_subelements=[TITLE_TAG],
    )
    item_ruleset["obligatory_attributes"] = [REGISTRATION_ATTRIBUTE]
    item_ruleset["max_occurence"] = 1
    validation_rules[CATALOG_ITEM_TAG] = [item_ruleset]

    title_ruleset = _permissive_ruleset(RULE_ID_TITLE_CONTENT, optional_attributes=["lang"])
    validation_rules[TITLE_TAG] = [title_ruleset]

    return validation_rules


CATALOG_XMLNS_DEF = {None: CATALOG_NAMESPACE}
