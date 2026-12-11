![PyPI - Python Version](https://img.shields.io/pypi/pyversions/validify) 
![PyPI - Status](https://img.shields.io/pypi/status/validify)
![PyPI - License](https://img.shields.io/pypi/l/validify)

`validify` is a rule-based validation module for assessing the structure of an xml tree, written in Python and built on top of the [lxml](https://lxml.de/) library. It currently covers a subset of the XML Schema 1.1 Definition.

### Requirements
- Python 3.5+
- [lxml](https://pypi.org/project/lxml/)
- [loguru](https://pypi.org/project/loguru/)

### Installation
The `validify` module can be found on [PyPI](https://pypi.org/project/validify/).
It can be installed by using pip:

`pip install validify`

Dependencies will be automatically fetched by pip.

### Basic usage
```python
import validify
validation_result = validify.validate(input_file="validify/test.xml", input_elementtree=None, xmlns_def=None, validation_rules=None, message_lang=None, log_to_console=True, log_debug=False)
```

#### Parameters
- input_file (default: `None`): path to xml file which should be validated.
- input_elementtree (default: `None`): an etree.ElementTree object (parameter 'input_elementtree') can also be passed, instead of an input file string.
- xmlns_def (default: `None`): a namespace definition can be supplied as a python dictionary object (`{None: "default_namespace", "namespace_prefix": "another_namespace"}}`). 
- validation_rules (default: `None`): a python dictionary object containing the validation rules (see "Defining validation rules" below for an example.). An example rules dictionary is used if no value is supplied here.
- message_lang (default: `de`): language for validation message strings. Supported values are `en` and `de`.
- log_to_console (default: `True`): if `True`, validation and status messages are logged to console. If false, validation messages are only added to the results dict returned by `validfy`.
- log_debug (default: `False`): if `True`, debug status messages are logged to console. 

One of the paramaters `input_file` or `input_elementtree` should be passed for the library to produce validation results.

#### Defining validation rules
Validation rules are defined in a dictionary object (JSON-like structure):
```python
validation_rules = {}

validation_rules["element"] = []
ruleset = {}

ruleset["element_content_optional"] = False
ruleset["element_children_optional"] = False
ruleset["optional_attributes"] = ["valid_optional_attribute_01", "valid_optional_attribute_02"]
ruleset["obligatory_attributes"] = ["obligatory_attribute_01", "obligatory_attribute_02"]
ruleset["optional_subelements"] = ["optional_subelement_01", "optional_subelement_02"]
ruleset["obligatory_subelements"] = ["obligatory_subelement_01", "obligatory_subelement_02"]
ruleset["max_occurence"] = 2
ruleset["text_character_content_allowed"] = True
ruleset["tail_character_content_allowed"] = False

ruleset["allowed_values"] = ["valid_value_01", "valid_value_02"]
ruleset["allowed_patterns"] = ["^test-\d{4}$", "^test-\d{3}$"]
ruleset["allowed_datatypes"] = []
ruleset["attribute_def"] = []
ruleset["attribute_def"].append({"attribute_name": "valid_optional_attribute_01", "allowed_values": ["valid_value_01", "valid_value_02"],
                                 "allowed_patterns": ["^test-\d{4}$", "^test-\d{3}$"]})
ruleset["attribute_def"].append(
    {"attribute_name": "obligatory_attribute_01", "allowed_values": ["valid_value_01", "valid_value_02"],
     "allowed_patterns": []})


ruleset["rule_conditions"] = []
ruleset["rule_conditions"].append(
    {"text_values": ["valid_text_value"],
     "attribute_def": [{"attribute_name": "valid_attribute_name", "allowed_values": ["valid_value"]},
                       {"attribute_name": "another_valid_attribute_name", "allowed_values": ["valid_value"]}],
     "reference_elements": [{"element_name": "reference_element", "attribute_def": [{"attribute_name": "reference_test", "allowed_values": ["valid_value"]}],"preceding_elements": 1}]})


validation_rules["element"].append(ruleset)
```
Each element can be provided with one or more rulesets.
The `rule_conditions` definiton can be used when the ruleset should only be applied if the validated element contains the defined attribute(s) and attribute value(s). Besides the validated element, a reference element can also be defined and checked for attribute values. Currently, it must be a parent element of the validated element (parent level defined by `preceding_elements`).

#### Validation output
`validify.validate` returns a list containing the validation messages as dictionaries:
```python
[{'message_id': '0001', 'message_text ': 'Element example_element does not contain any subelements, although one or more subelements are expected.', 'element_name': '{namespace}example_element', 'local_name': 'example_element', 'element_sourceline': '23'}]
```

### Slice re-review with credentials (裁片复查)

Besides validating a complete XML roll with `validify.validate`, the package provides a slice entry point for deliveries where the reviewer only receives a **named sub-slice** (the selected element subtree) and a **credential** describing the original context that the slice no longer contains. The old `validate` call and its receipt shape are unchanged; the new entry is `validify.review_slice` (one slice) and `validify.review_slices` (a batch).

```python
from validify import review_slice

credential = {
    "node_id": "item-3",                 # original node id, traceable across slices
    "name": "item",                      # real qualified name of the slice root
    "namespace": "urn:example:library",  # optional; Clark tags are used for matching
    "same_name_children": 10,             # same-qualified-name children of the real parent
    "cut_at": "2026-12-10T08:00:00Z",    # optional cut instant (for rounds/time rules)
    "round_id": "round-2",               # optional round identifier
    "ancestors": [                       # nearest parent first; index i == preceding_elements i+1
        {"node_id": "shelf-1", "name": "shelf", "namespace": "urn:example:library",
         "attributes": {"id": "shelf-1"}, "same_name_children": 10},
        {"node_id": "room-1", "name": "room", "namespace": "urn:example:library",
         "attributes": {"status": "lending"}},
    ],
}

receipt = review_slice(slice_xml_or_element, credential, validation_rules=rules,
                       message_lang="en", log_to_console=False)
receipt["status"]          # "valid" | "confirmed_violations" | "pending_review"
receipt["findings"]        # Validify-shaped message dicts, anchored to the slice node
receipt["pending_checks"]  # evidence gaps that require external verification (待核)
```

The credential certifies real ancestor names, attributes, fixed depth, stable original node ids and same-name child counts; it never needs ancestor text. Rule conditions keep Validify's exact semantics (`reference_elements[*].preceding_elements` is a fixed level count), with three outcomes for the credential-based reference evaluation:

- `apply`: the fixed level exists, the qualified tag matches (same local name in a different namespace is a different element) and every certified attribute value satisfies the condition; the ruleset is checked with the same message ids and texts as a whole-document run.
- `skip`: one level is missing relative to `preceding_elements`, the qualified ancestor name differs, or a concrete certified value mismatches; the ruleset is not applied, exactly like Validify's `continue`.
- `pending`: the required level and name exist but the attribute has no concrete certified value (key absent from the evidence map, `None`, an alternative-value list such as `{"status": ["lending", "closed"]}`, or a timeline that cannot be resolved at `cut_at`). The check is reported in `pending_checks` and the conditional defect is neither confirmed nor silently passed.

`max_occurence` is evaluated from the credential's `same_name_children` count for the slice's exact qualified tag, so a single delivered item can produce its `0007` finding against the original parent's real sibling count without inventing the other siblings as reviewed elements. Findings always carry the admitted slice's `slice_id`/`node_id`; elements absent from the slice are never reported.

`review_slices([(slice, credential), ...], rules)` returns a batch receipt. Slices sharing the same real ancestor node, fixed coordinates and cut time with unresolved attribute evidence are correlated: the receipt enumerates the mutually exclusive reviewable worlds (for example `room@status=lending` makes the `due` rule fire on one slice, while `closed` makes the `closed_at` rule fire on the other) and marks the culprit assignment as ambiguous instead of guessing. Slices whose credentials point to different room nodes are never merged, so opposite concrete evidence yields the clean, re-checkable explanation.

Every receipt embeds its slice XML, normalized credential (real parent nodes, levels, cut time and counts) and rules. `reopen_receipt(receipt)` re-runs the same round coordinates deterministically; `reopen_receipt(receipt, credential_updates={slice_id: {...}})` re-opens a batch with supplementary evidence that resolves prior `pending` checks. The scenario-level behavior is covered by `validify/tests/test_slice_review.py`, including a cross-check that the slice findings for one node equal the filtered findings of a full `validify.validate` run on the original document. `validate_slice(...)` returns only the confirmed findings list, matching the return style of `validate`.

### XML Schema feature coverage
For now, a small subset of the [XML Schema](https://www.w3.org/TR/xmlschema11-1/) features is provided:
- Test if a ruleset applies by checking a reference element's text and attribute values
- Define if element childen and content are optional
- Define optional and obligatory attributes
- Define optional and obligatory subelements
- Define maximum occurence of an element
- Define if character content is allowed
- Define an element's allowed values (~ xs:enumeration)
- Define an element's allowed patterns (~ xs:pattern)
- Define an attribute's allowed values and patterns

This module is currently used for validating data deliveries in the [EAD XML application profile](https://wiki.deutsche-digitale-bibliothek.de/pages/viewpage.action?pageId=19010180), which are processed for ingesting in the metadata portals [Deutsche Digitale Bibliothek](https://www.ddb.de) and [Archivportal-D](https://www.archivportal-d.de). Therefore, supported features currently are nowhere near those provided by the XML Schema standard. Feature support is supposed to be gradually expanded, however.

The following features are planned for a future release:
- checking max/min text and attribute values
- validating string length
- support for pre-defined data types (i.e. `xs:ID`, `xs:NMTOKEN`)
- rule conditions: direct support for XPath and lxml's `itersiblings` and `iterancestors` methods.

### Development status
This package is in an early development stage. It should already work reliably for intended use cases, but documentation and stability of API are still lacking.