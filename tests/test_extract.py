from __future__ import annotations

import pytest

from tomlkit import parse
from tomlkit.exceptions import ExtractionError
from tomlkit.exceptions import ForbiddenReference


MASTER = """\
# master collection config

[[sources]]
id = "east"
title = "East warehouse"
decoder = "csv-standard"

# east's hand-written note travels with the selected table
[sources.notes]
owner = "east-team"
text = "keep verbatim"

[[sources]]
id = "south"
title = "South warehouse"
decoder = "csv-standard"

# south's note stays with south
[sources.notes]
owner = "south-team"
text = "south only"

[[sources]]
id = "north"
title = "North warehouse"
decoder = "parquet-north"

# decoder definitions
[decoders.csv-standard]
format = "csv"
delimiter = ","

[decoders.parquet-north]
format = "parquet"

[decoders.internal]
token = "do-not-share"
"""


def test_selected_source_keeps_its_own_same_named_subtable() -> None:
    doc = parse(MASTER)
    handoff = doc.extract({"sources": ["south"]}, permit=[])

    reread = parse(handoff.as_string())
    assert len(reread["sources"]) == 1
    element = reread["sources"][0]
    assert element["id"] == "south"
    assert element["notes"]["owner"] == "south-team"
    assert element["notes"]["text"] == "south only"
    # East's identical-looking subtable was not duplicated to fill south's.
    assert element["notes"]["owner"] != "east-team"


def test_selected_sources_keep_their_own_subtables_side_by_side() -> None:
    doc = parse(MASTER)
    handoff = doc.extract({"sources": ["east", "south"]}, permit=[])

    reread = parse(handoff.as_string())
    assert [element["id"] for element in reread["sources"]] == ["east", "south"]
    assert reread["sources"][0]["notes"]["owner"] == "east-team"
    assert reread["sources"][1]["notes"]["owner"] == "south-team"


def test_only_permitted_references_accompany_the_selection() -> None:
    doc = parse(MASTER)
    handoff = doc.extract(
        {"sources": ["east", "south"]},
        references={
            "east": ["decoders.csv-standard"],
            "south": ["decoders.csv-standard"],
        },
        permit=["decoders.csv-standard"],
    )

    rendered = handoff.as_string()
    assert rendered.count("[decoders.csv-standard]") == 1
    assert "parquet-north" not in rendered
    assert "internal" not in rendered
    assert "do-not-share" not in rendered
    assert "north" not in rendered

    reread = parse(rendered)
    assert [element["id"] for element in reread["sources"]] == ["east", "south"]
    assert (
        reread["decoders"]["csv-standard"].unwrap()
        == doc["decoders"]["csv-standard"].unwrap()
    )


def test_forbidden_reference_aborts_and_leaves_the_document_untouched() -> None:
    doc = parse(MASTER)
    before = doc.as_string()

    with pytest.raises(ForbiddenReference):
        doc.extract(
            {"sources": ["south"]},
            references={"south": ["decoders.internal"]},
            permit={
                "east": ["decoders.csv-standard"],
                "south": ["decoders.csv-standard"],
            },
        )

    assert doc.as_string() == before


def test_reference_shared_by_two_sources_is_emitted_once() -> None:
    content = """\
[[sources]]
id = "east"
decoder = "shared/csv"

[[sources]]
id = "south"
decoder = "shared/csv"

[decoders.shared]
[decoders.shared.csv]
kind = "csv"
sep = ","

[decoders.shared.csv.extra]
note = "only once"
"""
    doc = parse(content)
    handoff = doc.extract(
        {"sources": ["east", "south"]},
        references={
            "east": ["decoders.shared.csv"],
            "south": ["decoders.shared.csv"],
        },
        permit=["decoders.shared.csv"],
    )

    rendered = handoff.as_string()
    assert rendered.count("[decoders.shared.csv]") == 1
    assert rendered.count("[decoders.shared.csv.extra]") == 1

    reread = parse(rendered)
    for element in reread["sources"]:
        table = reread["decoders"]
        for segment in str(element["decoder"]).split("/"):
            table = table[segment]
        assert table.unwrap() == doc["decoders"]["shared"]["csv"].unwrap()


def test_comments_belonging_to_other_parts_do_not_follow_the_selection() -> None:
    content = """\
# east block comment
[[sources]]
id = "east"

[sources.decode]
x = 1

# south block comment
[[sources]]
id = "south"

[sources.decode]
x = 2

# trailing master comment
"""
    doc = parse(content)
    handoff = doc.extract({"sources": ["south"]}, permit=[])

    rendered = handoff.as_string()
    assert "east block comment" not in rendered
    assert "south block comment" not in rendered
    assert "trailing master comment" not in rendered
    assert parse(rendered).as_string() == rendered


def test_public_extract_helper_matches_the_document_method() -> None:
    import tomlkit

    doc = parse(MASTER)
    assert tomlkit.extract(doc, {"sources": ["east"]}, permit=[]).as_string() == (
        doc.extract({"sources": ["east"]}, permit=[]).as_string()
    )

    doc = parse(MASTER)
    handoff = doc.extract({"sources": ["east"]}, permit=[])
    handoff["sources"][0]["notes"]["owner"] = "changed"

    assert doc["sources"][0]["notes"]["owner"] == "east-team"


def test_missing_source_and_bad_selector_are_reported() -> None:
    doc = parse(MASTER)

    with pytest.raises(ExtractionError, match="does not exist in"):
        doc.extract({"sources": ["west"]}, permit=[])

    with pytest.raises(ExtractionError, match="is not an array of tables"):
        doc.extract({"decoders": []}, permit=[])
