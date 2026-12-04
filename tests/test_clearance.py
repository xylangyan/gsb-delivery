"""Tests for the strict pycountry-based clearance engine."""

import json

import pytest
import pycountry

from clearance.audit import (
    fuzzy_lookup_demonstration,
    verify_book_identity,
    verify_manifest_pair,
    verify_macro_authorization,
    verify_quotas,
    verify_same_card_both_manifests,
)
from clearance.engine import (
    FIELD_ALPHA_2,
    FIELD_ALPHA_3,
    FIELD_BIBLIOGRAPHIC,
    Card,
    InvalidCard,
    NEW_DESK,
    OLD_DESK,
    UnknownCardField,
    WorkOrder,
    exact_record,
    record_identity,
)
from clearance.report import (
    run_baseline,
    run_reissued,
    run_revoked,
)
from clearance.scenario import (
    REQUESTER_JIA,
    REQUESTER_YI,
    build_work_order,
)


def test_three_official_fields_resolve_to_one_record():
    de = exact_record(FIELD_ALPHA_2, "de")
    deu = exact_record(FIELD_ALPHA_3, "deu")
    ger = exact_record(FIELD_BIBLIOGRAPHIC, "ger")
    assert de is deu is ger
    assert record_identity(de) == "deu"


def test_exact_field_never_promotes_unsupported_value():
    # 'ger' is a bibliographic value, never an alpha_3 value.  Exact
    # validation rejects it; only the forbidden fuzzy helper would
    # accept it.
    assert exact_record(FIELD_ALPHA_3, "ger") is None
    assert fuzzy_lookup_demonstration("ger") == "deu"
    assert pycountry.languages.lookup("ger").alpha_3 == "deu"
    bad_card = Card(
        card_id="BAD",
        card_field=FIELD_ALPHA_3,
        card_value="ger",
        quota=1,
    )
    with pytest.raises(InvalidCard):
        bad_card.record()


def test_unknown_field_name_is_rejected():
    with pytest.raises(UnknownCardField):
        exact_record("common_name", "German")


def test_desk_field_licensing():
    deu = exact_record(FIELD_ALPHA_3, "deu")
    cmn = exact_record(FIELD_ALPHA_3, "cmn")
    zho = exact_record(FIELD_ALPHA_3, "zho")
    assert OLD_DESK.accepts(deu)
    assert OLD_DESK.accepts(zho)
    # cmn has no alpha_2 field, so the old desk cannot take it.
    assert not OLD_DESK.accepts(cmn)
    assert NEW_DESK.accepts(cmn)
    assert NEW_DESK.accepts(deu)


def test_ger_card_is_compatible_with_both_desks_via_its_record():
    # The ger card is signed on the bibliographic field, yet the old
    # desk only queries alpha_2.  It is still accepted because the
    # underlying deu record carries alpha_2=de.  Acceptance is therefore
    # based on the resolved record, not the signed field.
    ger_card = next(
        card for card in build_work_order().cards if card.card_id == "C_GER"
    )
    record = ger_card.record()
    assert ger_card.card_field == FIELD_BIBLIOGRAPHIC
    assert OLD_DESK.accepts(record)
    assert NEW_DESK.accepts(record)


def test_baseline_batch_optimum_protects_constrained_requester():
    solution = build_work_order().solve()
    by_book = {item.book_id: item for item in solution.assignments}
    assert solution.delivered_count == 2
    assert solution.macro_count == 1
    # The scarce single-quota ger card must go to 乙, who has no
    # alternative, rather than being greedily consumed by 甲.
    assert by_book["G_YI"].card_id == "C_GER"
    assert by_book["M_JIA"].card_id == "C_ZHO_AUTHORIZED"
    assert by_book["M_JIA"].macro_substitute is True
    undelivered = {item.book_id: item for item in solution.undeliverable}
    assert set(undelivered) == {"G_JIA"}
    assert "C_GER" in undelivered["G_JIA"].candidate_cards
    assert solution.invalid_cards == ["C_BAD_ALPHA3_GER"]


def test_greedy_per_book_choice_blocks_requester_yi():
    # Counterfactual: processing 甲 first and taking the most direct
    # card for every single book exhausts the ger card, leaving 乙 with
    # no drawable card.  The batch optimizer avoids exactly this.
    order = build_work_order()
    used: set[str] = set()
    greedy = {}
    for book in order.books:
        for card in order.cards:
            if card.card_id in used or not card.available_to(book.requester):
                continue
            try:
                options, _, _ = order._assignment_options(book)
            except Exception:
                continue
            if any(option.card_id == card.card_id for option in options):
                greedy[book.book_id] = card.card_id
                used.add(card.card_id)
                break
    assert greedy["G_JIA"] == "C_GER"
    assert "G_YI" not in greedy
    optimum = build_work_order().solve()
    delivered = {item.book_id for item in optimum.assignments}
    assert "G_YI" in delivered and "G_JIA" not in delivered


def test_same_card_used_on_both_manifests():
    solution = build_work_order().solve()
    for assignment in solution.assignments:
        cards = {leg.card_id for leg in assignment.legs}
        desks = {leg.desk_id for leg in assignment.legs}
        assert cards == {assignment.card_id}
        assert desks == {OLD_DESK.desk_id, NEW_DESK.desk_id}
    old_books = {entry.book_id for entry in solution.manifest(OLD_DESK)}
    new_books = {entry.book_id for entry in solution.manifest(NEW_DESK)}
    assert old_books == new_books


def test_original_precise_language_is_preserved_on_macro_leg():
    solution = build_work_order().solve()
    entry = next(
        entry
        for entry in solution.manifest(OLD_DESK)
        if entry.book_id == "M_JIA"
    )
    assert entry.record_alpha_3 == "cmn"
    assert entry.card_record_alpha_3 == "zho"
    assert entry.preserved_language == "alpha_3=cmn"
    assert entry.macro_substitute is True


def test_generic_zho_card_without_macro_authorization_is_not_misused():
    solution = build_work_order().solve()
    used = {item.card_id for item in solution.assignments}
    assert "C_ZHO_GENERIC" not in used
    m_jia_blockers = [
        reason
        for item in solution.undeliverable
        if item.book_id == "G_JIA"
        for reason in item.reasons
    ]
    assert any("C_ZHO_GENERIC" in reason for reason in m_jia_blockers)


def test_macro_edge_must_be_declared_on_work_order():
    order = build_work_order()
    order.macro_edges = {}
    solution = order.solve()
    assert all(
        item.book_id != "M_JIA" for item in solution.assignments
    )
    undelivered = {item.book_id: item for item in solution.undeliverable}
    assert "M_JIA" in undelivered


def test_direct_cmn_card_cannot_reach_old_desk_alone():
    cmn_book = next(
        book
        for book in build_work_order().books
        if book.book_id == "M_JIA"
    )
    order = WorkOrder(
        books=[cmn_book],
        cards=[
            Card(
                card_id="ONLY_CMN",
                card_field=FIELD_ALPHA_3,
                card_value="cmn",
                quota=1,
            )
        ],
    )
    solution = order.solve()
    assert solution.delivered_count == 0
    assert any(
        "lacks a field licensed by one desk" in reason
        for item in solution.undeliverable
        for reason in item.reasons
    )


def test_catalog_card_quota_is_per_distinct_book():
    order = build_work_order()
    order.revoke_quota("C_ZHO_AUTHORIZED")
    solution = order.solve()
    usage: dict[str, list[str]] = {}
    for item in solution.assignments:
        usage.setdefault(item.card_id, []).append(item.book_id)
    for card_id, books in usage.items():
        quota = next(
            card.quota for card in order.cards if card.card_id == card_id
        )
        assert len(books) <= quota


def test_reissued_card_delivers_all_three_books():
    _, solution, payload = run_reissued()
    assert solution.delivered_count == 3
    assert solution.macro_count == 1
    assert not solution.undeliverable
    assert payload["verification_errors"] == []


def test_revoked_quota_blocks_mandarin_and_uses_no_macro():
    order = build_work_order()
    order.revoke_quota("C_ZHO_AUTHORIZED")
    solution = order.solve()
    assert solution.macro_count == 0
    undelivered = {item.book_id: item for item in solution.undeliverable}
    assert "M_JIA" in undelivered
    zero_quota = next(
        card
        for card in order.cards
        if card.card_id == "C_ZHO_AUTHORIZED"
    )
    assert zero_quota.quota == 0
    assert any(
        "quota is zero" in reason
        for reason in undelivered["M_JIA"].reasons
    )


def test_all_report_runs_verify_clean():
    _, _, baseline = run_baseline()
    _, _, reissued = run_reissued()
    _, _, revoked = run_revoked()
    for payload in (baseline, reissued, revoked):
        assert payload["verification_errors"] == []


def test_persisted_manifests_verify_without_live_work_order(tmp_path):
    _, solution, payload = run_baseline()
    path = tmp_path / "manifests.json"
    path.write_text(json.dumps(payload["manifests"], ensure_ascii=False))
    reloaded = json.loads(path.read_text())
    quotas = {
        card_id: snapshot["quota"]
        for card_id, snapshot in payload["card_snapshot"].items()
    }
    errors = verify_manifest_pair(
        reloaded, quotas, macro_edges={"zho": {"cmn"}}
    )
    assert errors == []


def test_verifier_detects_tampered_card_value(tmp_path):
    _, _, payload = run_baseline()
    manifests = payload["manifests"]
    manifests[OLD_DESK.desk_id][0]["card_value"] = "deu"
    quotas = {
        card_id: snapshot["quota"]
        for card_id, snapshot in payload["card_snapshot"].items()
    }
    errors = verify_manifest_pair(
        manifests, quotas, macro_edges={"zho": {"cmn"}}
    )
    assert any("fails exact validation" in error for error in errors)


def test_verifier_detects_cross_manifest_card_disagreement():
    _, _, payload = run_baseline()
    manifests = payload["manifests"]
    manifests[NEW_DESK.desk_id][0]["card_id"] = "C_ZHO_GENERIC"
    errors = verify_same_card_both_manifests(manifests)
    assert errors


def test_verifier_detects_quota_overrun():
    _, _, payload = run_baseline()
    quotas = {
        card_id: 0
        for card_id in payload["card_snapshot"]
    }
    errors = verify_quotas(payload["manifests"], quotas)
    assert errors


def test_verifier_detects_undeclared_macro_edge():
    _, _, payload = run_baseline()
    entries = [
        entry
        for desk_entries in payload["manifests"].values()
        for entry in desk_entries
        if entry["macro_substitute"]
    ]
    errors = verify_macro_authorization(entries, macro_edges={})
    assert errors


def test_verifier_detects_book_identity_mismatch():
    _, _, payload = run_baseline()
    entry = payload["manifests"][OLD_DESK.desk_id][0]
    entry["record_alpha_3"] = "cmn"
    errors = verify_book_identity(entry)
    assert errors


def test_requester_eligibility_is_enforced():
    order = build_work_order()
    yi_books = [
        book for book in order.books if book.requester == REQUESTER_YI
    ]
    options, _, _ = order._assignment_options(yi_books[0])
    assert all(
        option.card_id != "C_ZHO_AUTHORIZED" for option in options
    )
    assert REQUESTER_JIA != REQUESTER_YI


def test_witness_solutions_share_optimal_cost():
    solution = build_work_order().solve()
    assert len(solution.optimal_cost_witnesses) == 2
    delivered_sets = sorted(
        tuple(sorted(witness))
        for witness in solution.optimal_cost_witnesses
    )
    # Both optimal witnesses deliver M_JIA via the authorized macro
    # card; they differ only in which German book takes the single ger
    # card quota.
    for witness in solution.optimal_cost_witnesses:
        assert witness["M_JIA"] == "C_ZHO_AUTHORIZED"
        assert len(witness) == 2
    german_cards = sorted(
        witness.get("G_YI", witness.get("G_JIA"))
        for witness in solution.optimal_cost_witnesses
    )
    assert german_cards == ["C_GER", "C_GER"]
    assert delivered_sets == [
        ("G_JIA", "M_JIA"),
        ("G_YI", "M_JIA"),
    ]
