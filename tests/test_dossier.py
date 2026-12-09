import datetime

import pytest

import toml
from toml.dossier import (
    DATE_LOCAL,
    DATE_OFFSET,
    DATE_ONLY,
    Dossier,
    FieldObservation,
    ROOT_ENTITY,
    StagePermit,
    StageReceipt,
    StageVolume,
    STATUS_APPROVED,
    STATUS_CARRIED,
    STATUS_OBSERVED_UNSIGNED,
    STATUS_PERMITTED_UNOBSERVED,
    STATUS_SIGNED_UNPERMITTED,
    STATUS_VIOLATION,
    date_type_of,
    snapshot_data,
)

EAST = ("supplier", "east")
WEST = ("supplier", "west")
BASE = ("price", "base")

BRIDGE_DOC = """
handoff_offset = 2026-01-02T03:04:05+08:00
handoff_local = 2026-01-02T03:04:05
handoff_day = 2026-01-02

[[supplier]]
id = "east"
name = "桥"
[supplier.price]
base = 7

[[supplier]]
id = "west"
name = "桥"
price = {base = 9}
"""


def make_dossier(volumes, receipts=None, permits=None,
                 stages=("intake", "binding", "review", "publication"),
                 **kwargs):
    dossier = Dossier(list(stages), **kwargs)
    for volume in volumes:
        dossier.add_volume(volume)
    for receipt in receipts or []:
        dossier.add_receipt(receipt)
    for permit in permits or []:
        dossier.add_permit(permit)
    return dossier


def text_volume(name, stage, text, work_orders=("WO-1",)):
    return StageVolume(name, stage, text=text, work_orders=list(work_orders))


def test_two_same_name_suppliers_keep_separate_prices():
    dossier = make_dossier([text_volume("v-intake", "intake", BRIDGE_DOC)])
    report = dossier.reconstruct()
    intake = report.snapshots["intake"]

    assert intake[EAST][BASE].value == 7
    assert intake[WEST][BASE].value == 9
    assert intake[EAST][BASE].style == "subtable"
    assert intake[WEST][BASE].style == "inline"
    assert intake[EAST][("name",)].value == "桥"
    assert intake[WEST][("name",)].value == "桥"


def test_three_handoff_date_types_are_distinguished():
    dossier = make_dossier([text_volume("v-intake", "intake", BRIDGE_DOC)])
    report = dossier.reconstruct()
    root = report.snapshots["intake"][ROOT_ENTITY]

    offset_value = root[("handoff_offset",)]
    local_value = root[("handoff_local",)]
    day_value = root[("handoff_day",)]

    assert offset_value.date_type == DATE_OFFSET
    assert isinstance(offset_value.value, datetime.datetime)
    assert offset_value.value.tzinfo is not None
    assert local_value.date_type == DATE_LOCAL
    assert isinstance(local_value.value, datetime.datetime)
    assert local_value.value.tzinfo is None
    assert day_value.date_type == DATE_ONLY
    assert isinstance(day_value.value, datetime.date)
    assert not isinstance(day_value.value, datetime.datetime)

    assert date_type_of(offset_value.value) == DATE_OFFSET
    assert date_type_of(local_value.value) == DATE_LOCAL
    assert date_type_of(day_value.value) == DATE_ONLY


def test_saved_volume_reopens_through_same_toml_read_port():
    volume = text_volume("v-intake", "intake", BRIDGE_DOC)
    dossier = make_dossier([volume])
    report = dossier.reconstruct()

    reopened = report.reopen(volume)
    assert reopened["supplier"][0]["price"]["base"] == 7
    assert reopened["supplier"][1]["price"]["base"] == 9
    assert toml.loads(volume.to_toml())["supplier"][1]["id"] == "west"


def test_west_keeps_nine_while_old_ledger_seven_is_unsigned_observation():
    intake = BRIDGE_DOC
    binding = """
[[supplier]]
id = "east"
name = "桥"
[supplier.price]
base = 7
[[supplier]]
id = "west"
name = "桥"
price = {base = 7}
"""
    publication = BRIDGE_DOC
    dossier = make_dossier([
        text_volume("v-intake", "intake", intake),
        text_volume("v-binding", "binding", binding),
        text_volume("v-publication", "publication", publication),
    ], receipts=[
        StageReceipt("R-east", "binding", ["WO-1"], [EAST],
                     [FieldObservation(BASE, 7)], signed=True),
        StageReceipt("R-west", "publication", ["WO-1"], [WEST],
                     [FieldObservation(BASE, 9)], signed=True),
    ], permits=[
        StagePermit("P-west", "publication", WEST, BASE,
                    allow_from=[7], allow_to=[9], source="R-west"),
    ])
    report = dossier.reconstruct()

    binding_change = report.get_change("binding", WEST, BASE)
    assert (binding_change.before, binding_change.after) == (9, 7)
    assert binding_change.status == STATUS_OBSERVED_UNSIGNED

    publication_change = report.get_change("publication", WEST, BASE)
    assert (publication_change.before,
            publication_change.after) == (7, 9)
    assert publication_change.status == STATUS_APPROVED
    assert report.final_value(WEST, BASE).value == 9
    assert report.conflicts == []


def test_signed_receipt_only_covers_listed_fields():
    intake = BRIDGE_DOC
    binding = """
[[supplier]]
id = "east"
name = "桥"
[supplier.price]
base = 7
[[supplier]]
id = "west"
name = "桥"
price = {base = 11}
note = "unlisted"
"""
    dossier = make_dossier([
        text_volume("v-intake", "intake", intake),
        text_volume("v-binding", "binding", binding),
    ], receipts=[
        StageReceipt("R-west", "binding", ["WO-1"], [WEST],
                     [FieldObservation(BASE, 11)], signed=True),
    ], permits=[
        StagePermit("P-west", "binding", WEST, BASE,
                    allow_from=[9], allow_to=[11], source="R-west"),
    ])
    report = dossier.reconstruct()

    assert report.get_change("binding", WEST, BASE).status == \
        STATUS_APPROVED
    note_change = report.get_change("binding", WEST, ("note",))
    assert note_change.status == STATUS_OBSERVED_UNSIGNED


def test_signed_change_without_matching_permit_is_own_state():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC),
    ], receipts=[
        StageReceipt("R-west", "intake", ["WO-1"], [WEST],
                     [FieldObservation(BASE, 9)], signed=True),
    ])
    report = dossier.reconstruct()
    assert report.get_change("intake", WEST, BASE).status == \
        STATUS_SIGNED_UNPERMITTED


def test_permit_whose_values_do_not_match_is_violation():
    dossier = make_dossier([
        text_volume("v-review", "review", BRIDGE_DOC),
    ], receipts=[
        StageReceipt("R-west", "review", ["WO-1"], [WEST],
                     [FieldObservation(BASE, 9)], signed=True),
    ], permits=[
        StagePermit("P-west", "review", WEST, BASE,
                    allow_from=[7], allow_to=[8], source="R-west"),
    ])
    report = dossier.reconstruct()
    assert report.get_change("review", WEST, BASE).status == \
        STATUS_VIOLATION


def test_permit_without_observation_is_separate_state():
    report = make_dossier([
        text_volume("v-review", "review", BRIDGE_DOC),
    ], permits=[
        StagePermit("P-note", "review", WEST, ("note",),
                    allow_to=["x"]),
    ]).reconstruct()
    note = report.get_change("review", WEST, ("note",))
    assert note.status == STATUS_PERMITTED_UNOBSERVED
    assert note.after is None
    assert note.sources == ["P-note"]

    base = report.get_change("review", WEST, BASE)
    assert base.status == STATUS_OBSERVED_UNSIGNED


def test_unlisted_original_fields_are_carried_forward():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC),
        text_volume("v-publication", "publication", BRIDGE_DOC),
    ])
    report = dossier.reconstruct()
    for stage in ("binding", "review"):
        change = report.get_change(stage, EAST, BASE)
        assert change.status == STATUS_CARRIED
        assert change.before == change.after == 7
    assert report.final_value(EAST, BASE).value == 7


def test_missing_middle_stage_has_two_openable_presumed_volumes():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC),
        text_volume("v-publication", "publication", BRIDGE_DOC),
    ], stages=("intake", "binding", "publication"), receipts=[
        StageReceipt("R-lost", "binding", ["WO-1"], ["桥"],
                     [FieldObservation(BASE, 8)], signed=True),
    ])
    report = dossier.reconstruct()

    assert report.interpretation_count == 2
    presumed = report.presumed_volumes
    assert len(presumed) == 2
    assert all(volume.inferred for volume in presumed)

    first = presumed[0].reopen()
    second = presumed[1].reopen()
    price_sets = [
        sorted(element["price"]["base"]
               for element in first["supplier"]),
        sorted(element["price"]["base"]
               for element in second["supplier"]),
    ]
    assert price_sets == [[7, 8], [8, 9]] or \
        price_sets == [[8, 9], [7, 8]]

    expected = [
        ("binding", presumed[0].label, [(EAST, BASE)]),
        ("binding", presumed[1].label, [(WEST, BASE)]),
    ]
    assert sorted(report.uncertain) == sorted(expected)


def test_provenance_keeps_origin_and_marks_uncertain_segment():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC),
        text_volume("v-publication", "publication", BRIDGE_DOC),
    ], stages=("intake", "binding", "publication"), receipts=[
        StageReceipt("R-lost", "binding", ["WO-1"], ["桥"],
                     [FieldObservation(BASE, 8)], signed=True),
    ])
    report = dossier.reconstruct()
    chain = report.field_provenance(EAST, BASE)

    assert [entry.stage for entry in chain] == [
        "intake", "binding", "publication"]
    assert [entry.value for entry in chain] == [7, 8, 7]
    assert [entry.source for entry in chain] == [
        "v-intake", "R-lost", "v-publication"]
    assert chain[0].certain is True
    assert chain[1].certain is False
    assert chain[2].certain is True

    west_chain = report.field_provenance(WEST, BASE)
    assert west_chain[1].value == 9
    assert west_chain[1].source == "carried"


def test_jointly_impossible_permits_report_conflicting_tickets_and_prices():
    dossier = make_dossier([
        text_volume("v-review", "review", BRIDGE_DOC),
    ], stages=("review",), permits=[
        StagePermit("PA", "review", WEST, BASE,
                    allow_from=[9], allow_to=[7], source="TA"),
        StagePermit("PB", "review", WEST, BASE,
                    allow_from=[9], allow_to=[9], source="TB"),
    ])
    report = dossier.reconstruct()
    assert len(report.conflicts) == 1
    conflict = report.conflicts[0]
    assert conflict.entity == WEST
    assert conflict.field == BASE
    assert set(conflict.sources) == {"TA", "TB", "v-review"}
    assert set(conflict.values) == {7, 9}


def test_partial_dispute_reads_only_related_bound_volumes():
    document = BRIDGE_DOC
    reads = []

    def reader(path):
        reads.append(path)
        return document

    dossier = Dossier(
        ["intake", "binding", "review", "publication"], reader=reader)
    for stage in ("intake", "binding", "review", "publication"):
        dossier.add_volume(StageVolume(
            "real-" + stage, stage,
            path="/archive/" + stage + ".toml",
            work_orders=["WO-1"]))
    for index in range(40):
        dossier.add_volume(StageVolume(
            "noise-" + str(index), "intake",
            path="/archive/noise-" + str(index) + ".toml",
            work_orders=["WO-OTHER"]))

    scoped = dossier.review("WO-1")
    report = scoped.reconstruct()

    assert len(scoped._volumes) == 4
    assert report.load_count == 4
    assert report.peak_volumes_held == 1
    assert reads == [
        "/archive/intake.toml",
        "/archive/binding.toml",
        "/archive/review.toml",
        "/archive/publication.toml",
    ]


def test_non_streaming_peak_tracks_all_bound_volumes():
    document = BRIDGE_DOC
    dossier = Dossier(["intake", "publication"],
                      reader=lambda path: document, streaming=False)
    for stage in ("intake", "publication"):
        dossier.add_volume(StageVolume(
            "real-" + stage, stage, path="/archive/" + stage + ".toml",
            work_orders=["WO-1"]))
    report = dossier.reconstruct()
    assert report.load_count == 2
    assert report.peak_volumes_held == 2
    assert sorted(report.loaded_names) == [
        "real-intake", "real-publication"]


def test_snapshot_data_distinguishes_root_and_entities():
    snapshot = snapshot_data(toml.loads(BRIDGE_DOC))
    assert set(snapshot) == {ROOT_ENTITY, EAST, WEST}
    assert snapshot[ROOT_ENTITY][("handoff_day",)].date_type == DATE_ONLY
    assert snapshot[WEST][BASE].style == "inline"


def test_review_scopes_receipts_and_permits():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC,
                    work_orders=("WO-1", "WO-2")),
    ], receipts=[
        StageReceipt("R-1", "intake", ["WO-1"], [WEST],
                     [FieldObservation(BASE, 9)], signed=True),
        StageReceipt("R-2", "intake", ["WO-2"], [WEST],
                     [FieldObservation(BASE, 5)], signed=True),
    ], permits=[
        StagePermit("P-1", "intake", WEST, BASE,
                    allow_to=[9], source="R-1"),
        StagePermit("P-2", "intake", WEST, BASE,
                    allow_to=[5], source="R-2"),
    ])
    scoped = dossier.review("WO-1")
    assert [receipt.receipt_id for receipt in scoped._receipts] == ["R-1"]
    assert [permit.permit_id for permit in scoped._permits] == ["P-1"]
    report = scoped.reconstruct()
    assert report.get_change("intake", WEST, BASE).status == \
        STATUS_APPROVED


def test_conflict_requires_multiple_target_values():
    dossier = make_dossier([
        text_volume("v-review", "review", BRIDGE_DOC),
    ], stages=("review",), permits=[
        StagePermit("PA", "review", WEST, BASE,
                    allow_from=[7], allow_to=[9], source="TA"),
        StagePermit("PB", "review", WEST, BASE,
                    allow_from=[7], allow_to=[9], source="TB"),
    ])
    report = dossier.reconstruct()
    assert report.conflicts == []
    change = report.get_change("review", WEST, BASE)
    assert change.status == STATUS_OBSERVED_UNSIGNED
    assert report.final_value(WEST, BASE).value == 9


def test_inline_and_subtable_prices_round_trip_with_attribution():
    dossier = make_dossier([text_volume("v", "intake", BRIDGE_DOC)])
    report = dossier.reconstruct()
    volume = report.volumes["intake"]
    reopened = report.reopen(volume)

    east = next(item for item in reopened["supplier"]
                if item["id"] == "east")
    west = next(item for item in reopened["supplier"]
                if item["id"] == "west")
    assert east["price"]["base"] == 7
    assert west["price"]["base"] == 9


def test_unknown_display_name_does_not_create_phantom_entity():
    dossier = make_dossier([
        text_volume("v-intake", "intake", BRIDGE_DOC),
    ], receipts=[
        StageReceipt("R-ghost", "intake", ["WO-1"], ["不存在"],
                     [FieldObservation(BASE, 3)]),
    ])
    report = dossier.reconstruct()
    entities = {entity for snapshot in report.snapshots.values()
                for entity in snapshot}
    assert all(entity in {ROOT_ENTITY, EAST, WEST}
               for entity in entities)


def test_console_output_reopens_real_volume(tmp_path, capsys):
    from toml.dossier import main

    path = tmp_path / "stage.toml"
    path.write_text(BRIDGE_DOC, encoding="utf-8")
    code = main([str(path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "supplier.east" in out
    assert "supplier.west" in out
    assert "price.base = 7 [subtable]" in out
    assert "price.base = 9 [inline]" in out
    assert "handoff_offset = 2026-01-02T03:04:05+08:00 [offset]" in out
    assert "handoff_local = 2026-01-02T03:04:05 [local]" in out
    assert "handoff_day = 2026-01-02 [date]" in out


def test_console_usage_error_without_arguments(capsys):
    from toml.dossier import main

    assert main([]) == 2
    assert "usage" in capsys.readouterr().err


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
