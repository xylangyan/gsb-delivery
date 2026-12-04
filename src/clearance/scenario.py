"""Countable small sample (小样) for the two-manifest clearance problem.

The sample deliberately exercises every rule in the work order:

* ``de`` / ``deu`` / ``ger`` are three official fields of the single
  pycountry record ``deu``.  The books pin different original fields so
  the reports show they share one identity.
* The original ``ger`` approval card has a single-book quota and is the
  only card requester 乙 may draw.  Requester 甲 additionally has a
  macrolanguage candidate.  A greedy per-book "most direct card"
  assignment would hand the scarce card to 甲 and block 乙; the batch
  optimizer maximizes delivered books first and macro substitutions
  last.
* A ``cmn`` book cannot reach the alpha_2-only old desk directly (the
  ``cmn`` record has no ``alpha_2``).  Its only two-manifest route is an
  explicitly authorized ``zho`` macrolanguage card whose work-order edge
  ``zho -> cmn`` is declared.  A generic ``zho`` card without that
  authorization must not be misused, and ``cmn`` is preserved.
* A card signed ``alpha_3=ger`` fails exact validation; only the fuzzy
  ``lookup()`` helper would promote it to the ``deu`` record, which the
  engine forbids.
"""

from __future__ import annotations

from dataclasses import asdict

from clearance.engine import (
    FIELD_ALPHA_2,
    FIELD_ALPHA_3,
    FIELD_BIBLIOGRAPHIC,
    Book,
    Card,
    WorkOrder,
)

REQUESTER_JIA = "甲"
REQUESTER_YI = "乙"


def build_work_order() -> WorkOrder:
    books = [
        Book(
            book_id="G_JIA",
            requester=REQUESTER_JIA,
            record_alpha_3="deu",
            exact_field=FIELD_ALPHA_2,
            exact_value="de",
            title="German copy requested by 甲 (original alpha_2 field)",
        ),
        Book(
            book_id="G_YI",
            requester=REQUESTER_YI,
            record_alpha_3="deu",
            exact_field=FIELD_ALPHA_3,
            exact_value="deu",
            title="German copy requested by 乙 (original alpha_3 field)",
        ),
        Book(
            book_id="M_JIA",
            requester=REQUESTER_JIA,
            record_alpha_3="cmn",
            exact_field=FIELD_ALPHA_3,
            exact_value="cmn",
            title="Mandarin copy requested by 甲 (precise cmn retained)",
        ),
    ]

    cards = [
        Card(
            card_id="C_GER",
            card_field=FIELD_BIBLIOGRAPHIC,
            card_value="ger",
            quota=1,
            macro_allowed=False,
            eligible_requesters=frozenset({REQUESTER_JIA, REQUESTER_YI}),
            origin="catalog_original",
            note="Original catalog card; one-book quota; both-desk compatible",
        ),
        Card(
            card_id="C_ZHO_AUTHORIZED",
            card_field=FIELD_ALPHA_2,
            card_value="zh",
            quota=1,
            macro_allowed=True,
            eligible_requesters=frozenset({REQUESTER_JIA}),
            origin="work_order",
            note="Explicit macro authorization; edge zho -> cmn declared",
        ),
        Card(
            card_id="C_ZHO_GENERIC",
            card_field=FIELD_ALPHA_3,
            card_value="zho",
            quota=1,
            macro_allowed=False,
            eligible_requesters=frozenset({REQUESTER_JIA}),
            origin="work_order",
            note="Generic zho signature only; no macro authorization",
        ),
        Card(
            card_id="C_CMN_DIRECT",
            card_field=FIELD_ALPHA_3,
            card_value="cmn",
            quota=1,
            macro_allowed=False,
            eligible_requesters=frozenset({REQUESTER_JIA}),
            origin="work_order",
            note="Direct cmn card; cmn has no alpha_2 so the old desk "
            "cannot accept it",
        ),
        Card(
            card_id="C_BAD_ALPHA3_GER",
            card_field=FIELD_ALPHA_3,
            card_value="ger",
            quota=1,
            macro_allowed=False,
            eligible_requesters=frozenset({REQUESTER_JIA, REQUESTER_YI}),
            origin="work_order",
            note="ger is a bibliographic value, never an alpha_3 value",
        ),
    ]

    macro_edges = {"zho": {"cmn"}}
    order = WorkOrder(books=books, cards=cards, macro_edges=macro_edges)
    errors = order.validate_books()
    if errors:
        raise ValueError(f"invalid book pinning: {errors}")
    return order


def card_snapshot(order: WorkOrder) -> dict[str, dict]:
    snapshot: dict[str, dict] = {}
    for card in order.cards:
        try:
            record = card.record()
            identity = record.alpha_3
        except Exception:
            identity = None
        snapshot[card.card_id] = {
            "card_field": card.card_field,
            "card_value": card.card_value,
            "quota": card.quota,
            "macro_allowed": card.macro_allowed,
            "eligible_requesters": (
                sorted(card.eligible_requesters)
                if card.eligible_requesters is not None
                else None
            ),
            "resolved_alpha_3": identity,
            "origin": card.origin,
        }
    return snapshot


def solution_as_dict(solution) -> dict:
    return {
        "run_label": solution.run_label,
        "delivered_count": solution.delivered_count,
        "macro_substitution_count": solution.macro_count,
        "feasible_batch_solutions": solution.total_solutions,
        "equal_cost_witnesses": solution.optimal_cost_witnesses,
        "invalid_cards": solution.invalid_cards,
        "assignments": [asdict(item) for item in solution.assignments],
        "undeliverable": [asdict(item) for item in solution.undeliverable],
        "manifests": {
            desk_id: [entry.as_dict() for entry in entries]
            for desk_id, entries in solution.manifests.items()
        },
    }
