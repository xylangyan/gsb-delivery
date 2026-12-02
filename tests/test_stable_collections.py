from collections.abc import Mapping
from io import BytesIO
import sys

import pytest

import tomli_w

if sys.version_info >= (3, 11):
    import tomllib as tomli
else:
    import tomli


class LiveTable(Mapping):
    """A mapping that logs every ``items()`` read against a shared ledger."""

    def __init__(self, content: dict, ledger: list, label: str):
        self._content = content
        self._ledger = ledger
        self.label = label

    def __getitem__(self, key):
        return self._content[key]

    def __iter__(self):
        return iter(self._content)

    def __len__(self):
        return len(self._content)

    def items(self):
        self._ledger.append(self.label)
        return super().items()


class ChangingLiveTable(Mapping):
    """First read reports temperature 10, every repeated read reports 20."""

    def __init__(self, ledger: list, label: str):
        self._ledger = ledger
        self.label = label
        self._reads = 0

    def __getitem__(self, key):
        if key != "temperature":
            raise KeyError(key)
        return 10 if self._reads <= 1 else 20

    def __iter__(self):
        return iter(("temperature",))

    def __len__(self):
        return 1

    def items(self):
        self._ledger.append(self.label)
        self._reads += 1
        temperature = 10 if self._reads == 1 else 20
        return iter([("temperature", temperature)])


def test_stable_mode_reads_shared_mapping_only_once():
    ledger: list[str] = []
    live = ChangingLiveTable(ledger, "shared")
    long_description = "x" * 200
    doc = {
        "parameters": live,
        "devices": [
            live,
            {"description": long_description},
        ],
    }

    output = tomli_w.dumps(doc, stable_collections=True)
    parsed = tomli.loads(output)

    assert parsed["parameters"]["temperature"] == 10
    assert parsed["devices"][0]["temperature"] == 10
    # The same live mapping object is read exactly once per export.
    assert ledger == ["shared"]
    # The long second device forces the array-of-tables syntax.
    assert output.count("[[devices]]") == 2


def test_stable_mode_reads_independent_equal_mappings_separately():
    ledger: list[str] = []
    first = LiveTable({"temperature": 10}, ledger, "first")
    second = LiveTable({"temperature": 10}, ledger, "second")
    doc = {"a": first, "b": second}

    output = tomli_w.dumps(doc, stable_collections=True)
    parsed = tomli.loads(output)

    assert parsed == {"a": {"temperature": 10}, "b": {"temperature": 10}}
    assert sorted(ledger) == ["first", "second"]


def test_stable_mode_reexport_picks_up_current_values():
    ledger: list[str] = []
    live = LiveTable({"temperature": 10}, ledger, "shared")
    doc = {"parameters": live, "devices": [live]}

    first = tomli.loads(tomli_w.dumps(doc, stable_collections=True))
    assert first["parameters"]["temperature"] == 10

    live._content["temperature"] = 30
    second = tomli_w.dumps(doc, stable_collections=True)
    assert tomli.loads(second)["parameters"]["temperature"] == 30
    # Each export performs its own single read of the mapping.
    assert ledger == ["shared", "shared"]


def test_stable_mode_renders_like_default_for_plain_dicts():
    doc = {
        "table": {"nested": {}, "val3": 3},
        "aot": [{"a": 1}, {"b": "x" * 120}],
        "val2": 2,
    }
    assert tomli_w.dumps(doc) == tomli_w.dumps(doc, stable_collections=True)


def test_stable_mode_allows_parallel_references_to_one_subtable():
    sub = {"inner": 1}
    doc = {"a": sub, "b": sub}
    parsed = tomli.loads(tomli_w.dumps(doc, stable_collections=True))
    assert parsed == {"a": {"inner": 1}, "b": {"inner": 1}}


def test_stable_mode_detects_indirect_cycle_with_both_locations():
    a: dict = {}
    b: dict = {}
    a["b"] = b
    b["a"] = a
    doc = {"a": a}

    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, stable_collections=True)
    message = str(exc_info.value)
    assert "'a'" in message
    assert "'a.b.a'" in message


def test_stable_mode_detects_self_cycle():
    table: dict = {}
    table["self"] = table
    doc = {"x": table}

    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, stable_collections=True)
    message = str(exc_info.value)
    assert "'x'" in message
    assert "'x.self'" in message


def test_stable_mode_cycle_through_array_reports_locations():
    inner: dict = {}
    inner["back"] = [inner]
    doc = {"outer": inner}

    with pytest.raises(ValueError) as exc_info:
        tomli_w.dumps(doc, stable_collections=True)
    message = str(exc_info.value)
    assert "'outer'" in message
    assert "'outer.back[0]'" in message


def test_stable_dump_writes_nothing_on_cycle():
    fp = BytesIO()
    table: dict = {}
    table["self"] = table

    with pytest.raises(ValueError):
        tomli_w.dump({"x": table}, fp, stable_collections=True)
    assert fp.getvalue() == b""


def test_stable_dump_writes_nothing_on_unserializable_value():
    fp = BytesIO()
    with pytest.raises(TypeError):
        tomli_w.dump({"bad": bytearray()}, fp, stable_collections=True)
    assert fp.getvalue() == b""


def test_stable_dump_writes_full_document_on_success():
    fp = BytesIO()
    tomli_w.dump({"k": "v"}, fp, stable_collections=True)
    assert tomli.loads(fp.getvalue().decode()) == {"k": "v"}


def test_default_mode_keeps_legacy_streaming_behavior():
    ledger: list[str] = []
    live = LiveTable({"temperature": 10}, ledger, "shared")
    doc = {"parameters": live, "devices": [live]}

    parsed = tomli.loads(tomli_w.dumps(doc))
    assert parsed["parameters"]["temperature"] == 10
    assert parsed["devices"][0]["temperature"] == 10
    # Without the opt-in flag every occurrence reads the live mapping again.
    assert ledger == ["shared", "shared"]


def test_explicitly_disabled_stable_mode_matches_default():
    doc = {"table": {"nested": 1}}
    assert tomli_w.dumps(doc) == tomli_w.dumps(doc, stable_collections=False)
