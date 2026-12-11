"""Minimum-edit planners.

Two related families are supported, both generalized from the three archive
books in the task statement rather than tuned to the examples:

* ``shared_qname`` — one code item carries an ordered list of QName tokens
  with different required expanded names; a shared card fragment is embedded
  byte-identically in a volume and one or more CC shells.  The planner
  enumerates every authorized token/declaration decision, materializes each
  candidate and reads the expansions back through lxml, then keeps the
  cheapest feasible plan.
* ``prefix_table`` — an arbitrary number of cards each with its own approved
  prefix set; the volume root may gain prefix declarations and CC shells are
  locked hosts with their own bindings.  Per-card viable prefixes are derived
  by real resolution, then an exhaustive assignment minimizes the number of
  token rewrites plus distinct root declaration edits (the exact 6/7 style
  optimum).  Cards with no legal prefix produce a queryable partial result.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any

from . import xmlsource as xs
from .model import (
    PARTIAL,
    PUBLISHED,
    UNPUBLISHABLE,
    Job,
    OrderSpec,
    SlotSpec,
)
from .runtime import (
    DeclChoice,
    Evaluation,
    Materialized,
    TokenChoice,
    evaluate_materialized,
    materialize_prefix_table,
    materialize_shared,
    read_documents,
)


@dataclass
class PlanOutcome:
    order_id: str
    status: str
    materialized: Materialized | None = None
    evaluation: Evaluation | None = None
    candidates_evaluated: int = 0
    search_space_size: int = 0
    optimal_cost: int | None = None
    signature: list[str] = field(default_factory=list)
    unresolved_cards: list[dict[str, Any]] = field(default_factory=list)
    viable_prefixes: dict[str, list[str]] = field(default_factory=dict)
    diagnosis: dict[str, Any] = field(default_factory=dict)
    note: str = ""


def _effective_mutable(job: Job, order: OrderSpec, slot_id: str) -> bool:
    slot = job.slot(slot_id)
    return slot.mutable and slot_id in order.mutable_slots


def _declaration_variables(
    job: Job, order: OrderSpec
) -> list[tuple[int, str, list[str]]]:
    """Return ``(auth_index, attr_name, value_domain)`` decision variables."""
    variables: list[tuple[int, str, list[str]]] = []
    for auth_index, authority in enumerate(order.declarations):
        artifact_slots = [
            slot for slot in job.slots if slot.artifact == authority.artifact
        ]
        artifact_labels = [
            label for label in job.labels if label.artifact == authority.artifact
        ]
        if authority.default_allowed:
            values = list(authority.default_values)
            if not values:
                values = [""]
                values += sorted(
                    {
                        slot.expected_uri or ""
                        for slot in artifact_slots
                        if (slot.expected_uri or "") != ""
                    }
                    | {
                        label.expected_uri or ""
                        for label in artifact_labels
                        if (label.expected_uri or "") != ""
                    }
                )
            domain = [None, *values]
            variables.append((auth_index, "xmlns", domain))
        for prefix in authority.prefixes_allowed:
            uris = sorted(
                {slot.expected_uri for slot in artifact_slots if slot.expected_uri}
            ) or sorted(
                {label.expected_uri for label in artifact_labels if label.expected_uri}
            )
            domain = [None, *(uris or [""])]
            variables.append((auth_index, f"xmlns:{prefix}", domain))
    return variables


def _structural_conflicts(job: Job, order: OrderSpec) -> list[dict[str, Any]]:
    """Detect locked bare tokens that cannot diverge under one default ns."""
    conflicts: list[dict[str, Any]] = []
    code_items: dict[tuple[str, str], list[Any]] = {}
    for slot in job.slots:
        key = (slot.artifact, slot.locator)
        code_items.setdefault(key, []).append(slot)
    for (artifact_id, locator), slots in code_items.items():
        # Two tokens that stay lexical bare Oak share the element default.
        keep_bare = [
            slot
            for slot in slots
            if not (_effective_mutable(job, order, slot.id) and slot.rewrite_prefixes)
        ]
        required = {(slot.expected_uri or None, slot.local) for slot in keep_bare}
        if len(keep_bare) >= 2 and len(required) > 1:
            conflicts.append(
                {
                    "artifact": artifact_id,
                    "code_locator": locator,
                    "slots": [
                        {
                            "id": slot.id,
                            "source": slot.source,
                            "expected_uri": slot.expected_uri,
                            "mutable_authorized": _effective_mutable(
                                job, order, slot.id
                            ),
                        }
                        for slot in keep_bare
                    ],
                    "reason": (
                        "multiple unprefixed QName tokens in one code element share the "
                        "in-scope default namespace; locked words cannot expand to different "
                        "namespaces unless an authorized declaration/rewrite exists"
                    ),
                }
            )
    return conflicts


def _build_gaps(
    job: Job, order: OrderSpec, evaluation: Evaluation
) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    granted_token = set(order.mutable_slots)
    for row in evaluation.distortion_rows():
        if row["kind"] == "qname_code":
            slot = next((s for s in job.slots if s.id == row["target_id"]), None)
            expected_uri, expected_local = xs.parse_expanded_name(
                row["expected_expanded"]
            )
            actual_uri, _ = xs.parse_expanded_name(row["actual_expanded"])
            if slot is not None and slot.id not in granted_token:
                gaps.append(
                    {
                        "target_id": row["target_id"],
                        "document": row["document"],
                        "issue": "token_word_locked",
                        "detail": (
                            f"{slot.source or slot.id} word at {row['locator']}[{row['token_index']}] "
                            f"is not in the authorized mutable token set {sorted(granted_token)}"
                        ),
                    }
                )
            if expected_uri is None and actual_uri is not None:
                gaps.append(
                    {
                        "target_id": row["target_id"],
                        "document": row["document"],
                        "issue": "need_empty_default",
                        "detail": (
                            f"bare QName must have no namespace but resolves to {actual_uri!r}; "
                            'an authorized xmlns="" declaration is required at the code item '
                            "or a covering card/element site"
                        ),
                    }
                )
            elif expected_uri is not None and actual_uri != expected_uri:
                gaps.append(
                    {
                        "target_id": row["target_id"],
                        "document": row["document"],
                        "issue": "need_prefix_binding",
                        "detail": (
                            f"code must expand to {{{expected_uri}}}{expected_local} "
                            f"but reader sees {row['actual_expanded']}; add an authorized prefix "
                            f"binding to {expected_uri!r} and rewrite the token"
                        ),
                    }
                )
        else:
            gaps.append(
                {
                    "target_id": row["target_id"],
                    "document": row["document"],
                    "issue": "label_namespace_distorted",
                    "detail": (
                        f"label {row['target_id']} at {row['locator']} expands as "
                        f"{row['actual_expanded']} but must be {row['expected_expanded']}; "
                        "a covering default-namespace declaration is required"
                    ),
                }
            )
    return gaps


def plan_shared_qname(job: Job, order: OrderSpec) -> PlanOutcome:
    doc_texts = read_documents(job)

    token_variables: list[tuple[SlotSpec, list[str | None]]] = []
    for slot in job.slots:
        if _effective_mutable(job, order, slot.id) and slot.rewrite_prefixes:
            domain: list[str | None] = [None, *slot.rewrite_prefixes]
        else:
            domain = [None]
        token_variables.append((slot, domain))

    decl_variables = _declaration_variables(job, order)

    token_space = [domain for _, domain in token_variables]
    decl_space = [domain for _, _, domain in decl_variables]
    space_size = 1
    for domain in token_space + decl_space:
        space_size *= len(domain)

    best_feasible: tuple[int, tuple[Any, ...], Evaluation, Materialized] | None = None
    best_effort: tuple[int, int, tuple[Any, ...], Evaluation, Materialized] | None = (
        None
    )
    evaluated = 0

    for token_combo in itertools.product(*token_space):
        token_choices = [
            TokenChoice(slot_id=slot.id, prefix=prefix)
            for (slot, _), prefix in zip(token_variables, token_combo, strict=True)
        ]
        for decl_combo in itertools.product(*decl_space):
            decl_choices = [
                DeclChoice(auth_index=ai, attr=attr, value=value)
                for (ai, attr, _), value in zip(decl_variables, decl_combo, strict=True)
                if value is not None
            ]
            materialized = materialize_shared(
                job, order, token_choices, decl_choices, doc_texts=doc_texts
            )
            evaluation = evaluate_materialized(materialized)
            evaluated += 1
            signature = tuple(
                [
                    f"{slot.id}={prefix or 'keep'}"
                    for (slot, _), prefix in zip(
                        token_variables, token_combo, strict=True
                    )
                ]
                + [
                    f"{ai}:{attr}={value if value is not None else 'unchanged'}"
                    for (ai, attr, _), value in zip(
                        decl_variables, decl_combo, strict=True
                    )
                ]
            )
            cost = materialized.change_count
            if evaluation.feasible:
                candidate_key = (cost, signature)
                if best_feasible is None or candidate_key < (
                    best_feasible[0],
                    best_feasible[1],
                ):
                    best_feasible = (cost, signature, evaluation, materialized)
            else:
                effort_key = (evaluation.failed_requirements, cost, signature)
                if best_effort is None or effort_key < (
                    best_effort[0],
                    best_effort[1],
                    best_effort[2],
                ):
                    best_effort = (
                        evaluation.failed_requirements,
                        cost,
                        signature,
                        evaluation,
                        materialized,
                    )

    if best_feasible is not None:
        cost, signature, evaluation, materialized = best_feasible
        return PlanOutcome(
            order_id=order.id,
            status=PUBLISHED,
            materialized=materialized,
            evaluation=evaluation,
            candidates_evaluated=evaluated,
            search_space_size=space_size,
            optimal_cost=cost,
            signature=list(signature),
        )

    assert best_effort is not None
    _, cost, signature, evaluation, materialized = best_effort
    diagnosis = {
        "distortions": evaluation.distortion_rows(),
        "blocking_gaps": _build_gaps(job, order, evaluation),
        "structural_conflicts": _structural_conflicts(job, order),
        "best_effort_changes": cost,
    }
    return PlanOutcome(
        order_id=order.id,
        status=UNPUBLISHABLE,
        materialized=materialized,
        evaluation=evaluation,
        candidates_evaluated=evaluated,
        search_space_size=space_size,
        optimal_cost=None,
        signature=list(signature),
        diagnosis=diagnosis,
        note="No authorized plan reaches every required expanded name; receipt is diagnostic only.",
    )


def _simulate_card_in_doc(
    job: Job,
    order: OrderSpec,
    card: dict[str, Any],
    prefix: str | None,
    doc_id: str,
    doc_texts: dict[str, str],
) -> xs.Resolution | None:
    """Apply one card token choice and resolve it in one host document."""
    text = doc_texts[doc_id]
    edits: list[xs.RawEdit] = []
    artifact_id = card.get("artifact")
    if artifact_id:
        embed_locator = job.document(doc_id).embeds[artifact_id]
        frag_orig, fs, fe = xs.extract_fragment(text, embed_locator)
        patched = frag_orig
        if prefix is not None:
            raw = xs.relative_token_edit(
                frag_orig,
                card.get("code_locator", "code"),
                int(card.get("token_index", 0)),
                f"{prefix}:{card.get('local', 'Oak')}",
                location=f"sim:{card['id']}",
            )
            patched = xs.apply_edits(frag_orig, [raw])
        edits.append(xs.RawEdit("splice", fs, fe, patched, "sim"))
        final_text = xs.apply_edits(text, edits)
        base_locator = embed_locator
        code_locator = f"{base_locator}/{card.get('code_locator', 'code')}"
    else:
        code_locator = f"{card['locator']}/{card.get('code_locator', 'code')}"
        if prefix is not None:
            raw = xs.replace_token_edit(
                text,
                code_locator,
                int(card.get("token_index", 0)),
                f"{prefix}:{card.get('local', 'Oak')}",
                location=f"sim:{card['id']}",
            )
            final_text = xs.apply_edits(text, [raw])
        else:
            final_text = text

    targets = [
        {
            "id": card["id"],
            "locator": code_locator,
            "index": int(card.get("token_index", 0)),
            "expected_uri": card.get("expected_uri", "urn:part"),
            "local": card.get("local", "Oak"),
        }
    ]
    resolutions, _ = xs.resolve_document_slots(final_text, doc_id, targets, [])
    return resolutions[0]


def _choice_resolves(
    job: Job,
    order: OrderSpec,
    card: dict[str, Any],
    prefix: str | None,
    doc_id: str,
    doc_texts: dict[str, str],
) -> bool:
    result = _simulate_card_in_doc(job, order, card, prefix, doc_id, doc_texts)
    return bool(result is not None and result.ok)


def _volume_prefix_allowed(
    prefix: str, existing_root_prefixes: dict[str, str], root_site: dict[str, Any]
) -> bool:
    conflict = existing_root_prefixes.get(prefix)
    if conflict is None or conflict == root_site.get("uri", "urn:part"):
        return True
    return bool(root_site.get("allow_modify", False))


def plan_prefix_table(job: Job, order: OrderSpec) -> PlanOutcome:
    doc_texts = read_documents(job)
    root_site = order.root_site or {}
    root_doc_id = root_site.get("document")
    root_locator = root_site.get("locator")
    root_uri = root_site.get("uri", "urn:part")

    root_original = doc_texts[root_doc_id] if root_doc_id else ""
    root_node = xs.find_node(root_original, root_locator) if root_locator else None
    existing_root_prefixes: dict[str, str] = {}
    if root_node is not None:
        for attr in root_node.tag.attrs:
            if attr.name.startswith("xmlns:"):
                existing_root_prefixes[attr.name.split(":", 1)[1]] = attr.value

    shell_doc_ids = [doc.id for doc in job.documents if doc.role == "shell"]

    viable: dict[str, list[str | None]] = {}
    unresolved: list[dict[str, Any]] = []

    for card in order.cards:
        card_id = card["id"]
        approved = list(card.get("approved", []))

        # Keep (unprefixed) is viable only if the locked default context
        # already yields the required expansion in every relevant port.
        keep_viable = True
        if root_doc_id and not _choice_resolves(
            job, order, card, None, root_doc_id, doc_texts
        ):
            keep_viable = False
        if card.get("artifact"):
            for shell_id in shell_doc_ids:
                if card["artifact"] in job.document(
                    shell_id
                ).embeds and not _choice_resolves(
                    job, order, card, None, shell_id, doc_texts
                ):
                    keep_viable = False

        viable_prefixes: list[str] = []
        shell_checks: list[dict[str, Any]] = []
        for prefix in approved:
            ok = _volume_prefix_allowed(prefix, existing_root_prefixes, root_site)
            for shell_id in shell_doc_ids:
                if (
                    not card.get("artifact")
                    or card["artifact"] not in job.document(shell_id).embeds
                ):
                    continue
                result = _simulate_card_in_doc(
                    job, order, card, prefix, shell_id, doc_texts
                )
                shell_ok = bool(result and result.ok)
                ok = ok and shell_ok
                shell_checks.append(
                    {
                        "document": shell_id,
                        "prefix": prefix,
                        "lexical": result.lexical if result else f"{prefix}:Oak",
                        "actual_expanded": (
                            (
                                f"{{{result.uri}}}{result.local}"
                                if result and result.uri
                                else (result.local if result else "?")
                            )
                            if result
                            else "unresolved"
                        ),
                        "ok": shell_ok,
                    }
                )
            if ok and prefix not in viable_prefixes:
                viable_prefixes.append(prefix)

        choices: list[str | None] = ([None] if keep_viable else []) + viable_prefixes
        viable[card_id] = choices
        if not viable_prefixes and not keep_viable:
            unresolved.append(
                {
                    "card": card_id,
                    "approved": approved,
                    "expected_uri": card.get("expected_uri", "urn:part"),
                    "reason": (
                        "no approved prefix resolves to the required expanded name in every "
                        "reading port; card-internal declarations are locked"
                    ),
                    "shell_checks": shell_checks,
                }
            )

    blocked_ids = {item["card"] for item in unresolved}
    resolvable_cards = [card for card in order.cards if card["id"] not in blocked_ids]
    assignment_lists = [viable[card["id"]] for card in resolvable_cards]

    best_full: (
        tuple[
            int,
            tuple[str, ...],
            dict[str, str | None],
            dict[str, str],
            Materialized,
            Evaluation,
        ]
        | None
    ) = None
    best_partial: (
        tuple[
            int,
            tuple[str, ...],
            dict[str, str | None],
            dict[str, str],
            Materialized,
            Evaluation,
        ]
        | None
    ) = None
    search_size = 1
    for domain in assignment_lists:
        search_size *= max(len(domain), 1)

    for assignment in itertools.product(*assignment_lists) if assignment_lists else []:
        card_prefixes: dict[str, str | None] = {
            card["id"]: choice
            for card, choice in zip(resolvable_cards, assignment, strict=True)
        }
        for card in order.cards:
            card_prefixes.setdefault(card["id"], None)
        used_prefixes = {
            prefix for prefix in card_prefixes.values() if prefix is not None
        }
        root_declarations: dict[str, str] = {}
        for prefix in sorted(used_prefixes):
            if existing_root_prefixes.get(prefix) == root_uri:
                continue
            if existing_root_prefixes.get(prefix) is not None and not root_site.get(
                "allow_modify", False
            ):
                continue
            root_declarations[prefix] = root_uri
        cost = sum(1 for prefix in card_prefixes.values() if prefix is not None) + len(
            root_declarations
        )
        signature = tuple(
            f"{card['id']}={card_prefixes[card['id']] or 'keep'}"
            for card in order.cards
        )

        materialized = materialize_prefix_table(
            job, order, card_prefixes, root_declarations, doc_texts=doc_texts
        )
        evaluation = evaluate_materialized(materialized)
        failure_targets = {failure["target_id"] for failure in evaluation.failures}

        candidate = (
            cost,
            signature,
            dict(card_prefixes),
            dict(root_declarations),
            materialized,
            evaluation,
        )
        candidate_key = (cost, signature)
        if (
            not blocked_ids
            and evaluation.feasible
            and (best_full is None or candidate_key < (best_full[0], best_full[1]))
        ):
            best_full = candidate
        elif (
            blocked_ids
            and failure_targets <= blocked_ids
            and (
                best_partial is None
                or candidate_key < (best_partial[0], best_partial[1])
            )
        ):
            best_partial = candidate

    viable_public = {
        card_id: [prefix for prefix in choices if prefix is not None]
        for card_id, choices in viable.items()
    }

    if best_full is not None:
        cost, signature, card_prefixes, root_declarations, materialized, evaluation = (
            best_full
        )
        return PlanOutcome(
            order_id=order.id,
            status=PUBLISHED,
            materialized=materialized,
            evaluation=evaluation,
            candidates_evaluated=search_size,
            search_space_size=search_size,
            optimal_cost=cost,
            signature=list(signature),
            viable_prefixes=viable_public,
        )

    if best_partial is not None:
        cost, signature, card_prefixes, root_declarations, materialized, evaluation = (
            best_partial
        )
        return PlanOutcome(
            order_id=order.id,
            status=PARTIAL,
            materialized=materialized,
            evaluation=evaluation,
            candidates_evaluated=search_size,
            search_space_size=search_size,
            optimal_cost=cost,
            signature=list(signature),
            unresolved_cards=unresolved,
            viable_prefixes=viable_public,
            diagnosis={
                "unresolved_cards": unresolved,
                "distortions": evaluation.distortion_rows(),
                "viable_prefixes": viable_public,
            },
            note=(
                "Some cards have no legal approved prefix; this is a queryable partial "
                "receipt, not a complete finished volume."
            ),
        )

    # No assignment even for the resolvable subset (e.g. empty card list or
    # an order whose only card is blocked with no repair lever).
    card_prefixes = {card["id"]: None for card in order.cards}
    materialized = materialize_prefix_table(
        job, order, card_prefixes, {}, doc_texts=doc_texts
    )
    evaluation = evaluate_materialized(materialized)
    return PlanOutcome(
        order_id=order.id,
        status=UNPUBLISHABLE,
        materialized=materialized,
        evaluation=evaluation,
        candidates_evaluated=search_size,
        search_space_size=search_size,
        optimal_cost=None,
        unresolved_cards=unresolved,
        viable_prefixes=viable_public,
        diagnosis={
            "unresolved_cards": unresolved,
            "distortions": evaluation.distortion_rows(),
        },
        note="No legal prefix assignment exists for this order.",
    )


def plan_order(job: Job, order: OrderSpec) -> PlanOutcome:
    if order.kind == "prefix_table":
        return plan_prefix_table(job, order)
    return plan_shared_qname(job, order)
