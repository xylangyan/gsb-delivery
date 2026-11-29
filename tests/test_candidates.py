import pytest

import usaddress
from usaddress import CandidateReport, candidates


FIELDS = {
    "AddressNumber": "house_number",
    "StreetNamePreDirectional": "street",
    "StreetName": "street",
    "StreetNamePostType": "street",
    "StreetNamePostDirectional": "street",
    "SecondStreetName": "street",
    "SecondStreetNamePostType": "street",
    "SecondStreetNamePostDirectional": "street",
    "PlaceName": "city",
    "StateName": "state",
    "ZipCode": "postcode",
    "OccupancyType": "unit",
    "OccupancyIdentifier": "unit",
    "USPSBoxType": "postal",
    "USPSBoxID": "postal",
}

STOREABLE = {
    "allowed_fields": {
        "house_number",
        "street",
        "city",
        "state",
        "postcode",
        "unit",
        "postal",
    },
    "allowed_roles": {
        "house_number": {"AddressNumber"},
        "street": {
            "StreetNamePreDirectional",
            "StreetName",
            "StreetNamePostType",
            "StreetNamePostDirectional",
            "SecondStreetName",
            "SecondStreetNamePostType",
            "SecondStreetNamePostDirectional",
        },
        "city": {"PlaceName"},
        "state": {"StateName"},
        "postcode": {"ZipCode"},
        "unit": {"OccupancyType", "OccupancyIdentifier"},
        "postal": {"USPSBoxType", "USPSBoxID"},
    },
}


def test_default_parse_and_tag_are_unchanged():
    address = "123 N Main St Apt 4 N"
    assert usaddress.parse(address) == [
        ("123", "AddressNumber"),
        ("N", "StreetNamePreDirectional"),
        ("Main", "StreetName"),
        ("St", "StreetNamePostType"),
        ("Apt", "OccupancyType"),
        ("4", "OccupancyIdentifier"),
        ("N", "OccupancyIdentifier"),
    ]
    fields, address_type = usaddress.tag(address)
    assert fields["OccupancyIdentifier"] == "4 N"
    assert address_type == "Street Address"


def test_real_address_returns_ranked_candidates_with_type_and_mass():
    report = candidates("123 N Main St Apt 4 N", FIELDS, STOREABLE)
    assert isinstance(report, CandidateReport)
    assert report.candidates
    assert report[0].address_type == "Street Address"
    probabilities = [candidate.probability for candidate in report]
    assert probabilities == sorted(probabilities, reverse=True)
    assert report.maximum_probability == pytest.approx(probabilities[0])
    assert 0 < report.accepted_probability <= 1 + 1e-9
    assert report.rejected_probability >= 0
    assert (
        report.accepted_probability + report.rejected_probability
        <= 1 + 1e-9
    )


def test_intersection_role_renaming_happens_before_mapping():
    address = "State & Lake, Chicago"
    report = candidates(
        address,
        {
            "StreetName": "street",
            "SecondStreetName": "cross_street",
            "IntersectionSeparator": "separator",
            "PlaceName": "city",
        },
        {
            "required_fields": {"street", "cross_street"},
            "allow_noncontiguous": True,
        },
        top_k=None,
    )
    intersection = report[0]
    assert intersection.address_type == "Intersection"
    assert intersection.fields["street"] == "State"
    assert intersection.fields["cross_street"] == "Lake"
    assert intersection.positions["street"] == (0,)
    assert intersection.positions["cross_street"] == (2,)


def test_mapping_is_applied_after_intersection_roles_are_known():
    # A mapping that collapses both street names must not hide the fact that
    # the roles were distinguished before mapping.  The collapse produces a
    # disjoint street run, which is only storable because the rule below
    # explicitly permits it.
    report = candidates(
        tokens=["State", "&", "Lake", "Chicago"],
        sequences=[
            [
                "StreetName",
                "IntersectionSeparator",
                "StreetName",
                "PlaceName",
            ]
        ],
        probabilities=[0.4],
        tag_mapping={
            "StreetName": "street",
            "SecondStreetName": "street",
            "IntersectionSeparator": None,
            "PlaceName": "city",
        },
        storage_rules={
            "allowed_fields": {"street", "city"},
            "allow_noncontiguous": True,
        },
        total_probability=1.0,
        top_k=None,
    )
    combined = report[0]
    assert combined.address_type == "Intersection"
    assert combined.fields["street"] == "State Lake"
    assert combined.positions["street"] == (0, 2)


def test_disjoint_token_runs_are_rejected_without_explicit_role_permission():
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=[["StreetName", "AddressNumber", "StreetNamePostType"]],
        probabilities=[0.7],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            # No field-level role statement, so the gap cannot be stored.
        },
        total_probability=1.0,
        top_k=None,
    )
    assert report.candidates == ()
    assert report.rejected_probability == pytest.approx(0.7)


def test_explicit_noncontiguous_role_permission_keeps_candidate():
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=[["StreetName", "AddressNumber", "StreetNamePostType"]],
        probabilities=[0.7],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
            "allow_noncontiguous": {"street": {"StreetName",
                                               "StreetNamePostType"}},
        },
        total_probability=1.0,
        top_k=None,
    )
    assert report.candidates
    assert report.candidates[0].positions["street"] == (0, 2)
    assert report.candidates[0].probability == pytest.approx(0.7)


def test_identical_outputs_merge_probabilities():
    sequences = [
        ["AddressNumber", "StreetName", "StreetNamePostType"],
        ["AddressNumber", "StreetName", "StreetName"],
        ["StreetName", "AddressNumber", "StreetNamePostType"],
    ]
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=sequences,
        probabilities=[0.26, 0.26, 0.38],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
            "allow_noncontiguous": True,
        },
        total_probability=1.0,
        top_k=None,
    )
    first, second = report.candidates
    assert first.fields == {"house_number": "1", "street": "A St"}
    assert first.probability == pytest.approx(0.52)
    assert first.positions == {"house_number": (0,), "street": (1, 2)}
    assert second.fields == {"house_number": "A", "street": "1 St"}
    assert second.probability == pytest.approx(0.38)


def test_sequences_with_different_roles_can_still_merge():
    # A trailing street-name label and a street-type label both map to the
    # same business field and cover the same original tokens, so the outputs
    # (fields, positions, address type) are indistinguishable and merge.
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=[
            ["AddressNumber", "StreetName", "StreetNamePostType"],
            ["AddressNumber", "StreetName", "StreetName"],
        ],
        probabilities=[0.26, 0.26],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
        },
        total_probability=1.0,
        top_k=None,
    )
    assert len(report.candidates) == 1
    assert report.candidates[0].probability == pytest.approx(0.52)


def test_same_house_number_value_from_different_sources_is_two_explanations():
    # Both sequences put the same text in house_number and the same text in
    # street, but the tokens come from different positions, so they must not
    # be merged.
    sequences = [
        ["AddressNumber", "StreetName"],
        ["StreetName", "AddressNumber"],
    ]
    report = candidates(
        tokens=["7", "7"],
        sequences=sequences,
        probabilities=[0.3, 0.2],
        tag_mapping={"AddressNumber": "house_number", "StreetName": "street"},
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName"},
            },
        },
        total_probability=1.0,
        top_k=None,
    )
    assert len(report.candidates) == 2
    assert report.candidates[0].fields["house_number"] == "7"
    assert report.candidates[0].positions["house_number"] == (0,)
    assert report.candidates[1].positions["house_number"] == (1,)
    assert report.candidates[0].probability == pytest.approx(0.3)
    assert report.candidates[1].probability == pytest.approx(0.2)


def test_higher_aggregate_mass_outranks_a_larger_single_sequence():
    sequences = [
        ["AddressNumber", "StreetName", "StreetNamePostType"],
        ["AddressNumber", "StreetName", "StreetName"],
        ["StreetName", "AddressNumber", "StreetNamePostType"],
    ]
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=sequences,
        probabilities=[0.26, 0.26, 0.38],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
            "allow_noncontiguous": True,
        },
        total_probability=1.0,
        top_k=3,
    )
    assert report.candidates[0].probability > report.candidates[1].probability
    assert report.candidates[0].probability == pytest.approx(0.52)


def test_rejected_mass_remains_visible_and_candidate_is_not_full_marks():
    sequences = [
        ["AddressNumber", "StreetName", "StreetNamePostType"],
        ["AddressNumber", "StreetName", "StreetName"],
        ["StreetName", "AddressNumber", "StreetNamePostType"],
        ["AddressNumber", "StreetName", "NotAddress"],
    ]
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=sequences,
        probabilities=[0.26, 0.26, 0.38, 0.10],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
            "NotAddress": "junk",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "required_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
            "allow_noncontiguous": True,
        },
        total_probability=1.0,
        top_k=3,
    )
    assert report.accepted_probability == pytest.approx(0.9)
    assert report.rejected_probability == pytest.approx(0.1)
    assert report.candidates[0].probability == pytest.approx(0.52)
    assert report.candidates[0].probability < 1.0
    assert report.maximum_probability == pytest.approx(0.52)


def test_top_k_reports_an_upper_bound_for_unlisted_explanations():
    sequences = [
        ["AddressNumber", "StreetName", "StreetNamePostType"],
        ["AddressNumber", "StreetNamePostType", "StreetName"],
        ["StreetName", "AddressNumber", "StreetNamePostType"],
        ["AddressNumber", "StreetName", "StreetName"],
        ["StreetName", "StreetName", "AddressNumber"],
        ["StreetName", "StreetNamePostType", "AddressNumber"],
        ["StreetNamePostType", "StreetName", "AddressNumber"],
        ["AddressNumber", "StreetNamePostType", "StreetName"],
    ]
    probabilities = [0.20, 0.18, 0.16, 0.12, 0.10, 0.08, 0.06, 0.04]
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=sequences,
        probabilities=probabilities,
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
            "allow_noncontiguous": True,
        },
        total_probability=0.94,
        top_k=2,
    )
    listed = sum(candidate.probability for candidate in report.candidates)
    assert listed < report.accepted_probability
    assert report.omitted_probability == pytest.approx(
        report.accepted_probability - listed
    )
    # All eight supplied sequences are storable (0.94 total), but only two
    # merged groups are listed.  The bound must cover the accepted-but-
    # unlisted third group.
    assert report.accepted_probability == pytest.approx(0.94)
    assert report.remaining_probability_bound == pytest.approx(
        report.omitted_probability + report.unlisted_probability_bound,
        abs=1e-9,
    )
    assert report.remaining_probability_bound == pytest.approx(
        0.94 - listed, abs=1e-9
    )
    assert report.remaining_probability_bound > 0.0


def test_unlisted_bound_covers_top_k_cut_and_unevaluated_sequences():
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=[
            ["AddressNumber", "StreetName", "StreetNamePostType"],
            ["StreetName", "AddressNumber", "StreetNamePostType"],
        ],
        probabilities=[0.3, 0.2],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "allow_noncontiguous": True,
        },
        total_probability=1.0,
        complete=False,
        top_k=1,
    )
    assert report.unlisted_probability_bound == pytest.approx(0.5)
    assert report.omitted_probability == pytest.approx(0.2)
    assert report.remaining_probability_bound == pytest.approx(0.7)


def test_short_samples_enumerate_every_sequence():
    report = candidates(
        "1 A St",
        {"AddressNumber": "house_number", "StreetName": "street",
         "StreetNamePostType": "street"},
        {"allowed_fields": {"house_number", "street"}},
        top_k=None,
    )
    assert report.complete
    assert report.unlisted_probability_bound == pytest.approx(0.0)
    assert report.accepted_probability + report.rejected_probability == (
        pytest.approx(1.0)
    )


def test_partial_reports_state_a_nonzero_tail_bound():
    report = candidates(
        "123 N Main St Apt 4 N Springfield IL 62701",
        FIELDS,
        STOREABLE,
        top_k=3,
        sequence_limit=64,
    )
    assert not report.complete
    assert report.unlisted_probability_bound > 0.0
    assert report.remaining_probability_bound > 0.0


def test_callable_storage_rule():
    def accept(draft):
        return draft.address_type == "Intersection"

    report = candidates(
        "State & Lake, Chicago",
        {"StreetName": "street", "SecondStreetName": "cross_street",
         "PlaceName": "city", "IntersectionSeparator": "separator"},
        accept,
        top_k=None,
    )
    assert report.candidates
    assert all(
        candidate.address_type == "Intersection"
        for candidate in report.candidates
    )


def test_require_storable_raises_when_nothing_matches():
    with pytest.raises(usaddress.UnstorableAddressError):
        usaddress.require_storable(
            "1 A St",
            {"AddressNumber": "house_number"},
            {"required_fields": {"does_not_exist"}},
        )


def test_top_candidate_matches_existing_tag_labels_and_probability():
    address = "1005 Gravenstein Hwy N Sebastopol CA"
    report = candidates(address, top_k=None)
    fields, address_type = usaddress.tag(address)
    assert report[0].address_type == address_type
    assert report[0].probability == pytest.approx(
        usaddress.TAGGER.probability(
            list(report[0].label_sequences[0])
        ),
        abs=1e-12,
    )
    # The best candidate's label sequence is the tagger's Viterbi sequence.
    parsed = usaddress.parse(address)
    usaddress.TAGGER.set(usaddress.tokens2features(list(
        token for token, _ in parsed
    )))
    assert list(report[0].label_sequences[0]) == list(
        label for _, label in parsed
    )


def test_merged_probability_never_exceeds_one():
    report = candidates("123 N Main St Apt 4 N", top_k=None)
    assert report.candidates[0].probability <= 1.0
    assert report.candidates[0].probability > 0.5
    assert report.candidates[0].probability < 1.0


def test_empty_and_non_address_inputs():
    empty = candidates("")
    assert empty.candidates == ()
    assert empty.accepted_probability == 0.0
    gibberish = candidates("----")
    assert isinstance(gibberish, CandidateReport)
    assert 0.0 <= gibberish.accepted_probability <= 1.0


def test_mapping_values_can_drop_tokens():
    report = candidates(
        "123 N Main St",
        {"AddressNumber": "house_number", "StreetNamePreDirectional": None},
        {"allowed_fields": {"house_number", "StreetName", "StreetNamePostType"}},
        top_k=None,
    )
    assert report.candidates
    assert "N" not in report.candidates[0].fields.values()
