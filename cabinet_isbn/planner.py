"""Fulfillment planner: strict edition identity, atomic tickets, exact maximization.

The planner never matches by publisher literal or by converted number alone.
Every allocation is bound to the reservation's stable edition id and to a
ticket whose approved grant explicitly covers both the source and the edition.

The joint plan is an exact maximum-cardinality selection of *complete*
reservations under the following resources:

* each registration record is consumed at most once;
* each ISBN identity class (ISBN-10 <-> 978-13 equivalence) supports at most
  one issuance commitment in the joint plan, except the two halves of one
  lawful co-issue bundle share the class claim;
* an exclusive whole-batch grant permission backs at most one committed ticket;
* a ticket touched by a selection is committed as a whole (its full manifest).

Cross-ticket collisions on a number class or an exclusive grant are registered
as actual :class:`ConflictRecord` entries, together with solo feasibility.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

from cabinet_isbn.evidence import check_evidence  # noqa: F401  (kept for API symmetry)
from cabinet_isbn.grants import get_policy, validate_ticket
from cabinet_isbn.ledger import InventoryLedger
from cabinet_isbn.lists import ListAuthority, reopen_all_lists
from cabinet_isbn.models import (
    AllocationUnit,
    BatchGrant,
    ConflictKind,
    ConflictParty,
    ConflictRecord,
    Fulfillment,
    LibraryPolicy,
    PlanResult,
    Registration,
    Reservation,
    Ticket,
    TicketOutcome,
    TicketOutcomeStatus as TOS,
    UnfulfilledReservation,
    WithdrawalResult,
)
from cabinet_isbn.numbers import are_mutually_convertible, inspect_number

DEFAULT_CLOCK = "2026-12-10T08:00:00Z"


class PlanningError(RuntimeError):
    pass


@dataclass
class _Candidate:
    registration: Registration
    ticket: Ticket
    grant: BatchGrant


@dataclass
class _Option:
    reservation_id: str
    kind: str
    units: list[AllocationUnit]
    reg_ids: tuple[str, ...]
    class_claims: tuple[str, ...]
    ticket_ids: tuple[str, ...]
    grant_ids: tuple[str, ...]
    exclusive_grants: tuple[str, ...]
    source_id: str
    coissue_group_id: str | None

    def signature(self) -> tuple:
        return (self.reservation_id, self.kind, self.reg_ids, self.ticket_ids)


@dataclass
class _SearchState:
    used_regs: set[str] = field(default_factory=set)
    used_classes: set[str] = field(default_factory=set)
    used_exclusive_grants: set[str] = field(default_factory=set)
    consumed_by_ticket: dict[str, set[str]] = field(default_factory=dict)
    chosen: list[_Option] = field(default_factory=list)


class Planner:
    """Plan joint fulfillment over a ledger, grants, policies and tickets."""

    def __init__(
        self,
        ledger: InventoryLedger,
        grants: dict[str, BatchGrant],
        policies: dict[str, LibraryPolicy] | None = None,
        authority: ListAuthority | None = None,
        clock: str = DEFAULT_CLOCK,
    ) -> None:
        self.ledger = ledger
        self.grants = grants
        self.policies = policies or {}
        self.authority = authority or ListAuthority()
        self.clock = clock

    # ------------------------------------------------------------------ plan

    def plan(
        self,
        tickets: list[Ticket],
        reservations: list[Reservation],
        case_id: str = "case",
        legacy_comparison: dict | None = None,
    ) -> PlanResult:
        lists = reopen_all_lists(self.ledger, authority=self.authority, generated_at=self.clock)
        entry_by_id = {
            entry.registration_id: entry
            for cabinet_list in lists.values()
            for entry in cabinet_list.entries
        }

        validations = {
            ticket.ticket_id: validate_ticket(ticket, self.ledger, self.grants)
            for ticket in tickets
        }
        ticket_by_id = {ticket.ticket_id: ticket for ticket in tickets}

        admitted: dict[str, Ticket] = {}
        outcomes: dict[str, TicketOutcome] = {}

        for ticket in tickets:
            validation = validations[ticket.ticket_id]
            if ticket.status == "withdrawn":
                outcomes[ticket.ticket_id] = TicketOutcome(
                    ticket_id=ticket.ticket_id,
                    grant_id=ticket.grant_id,
                    status=TOS.WITHDRAWN,
                    valid=validation.ok,
                    errors=validation.errors,
                    registration_ids=list(ticket.registration_ids),
                    committed_registration_ids=[],
                    fulfillment_ids=[],
                    reasons=["票已撤票"],
                )
                continue
            if not validation.ok:
                outcomes[ticket.ticket_id] = TicketOutcome(
                    ticket_id=ticket.ticket_id,
                    grant_id=ticket.grant_id,
                    status=TOS.REJECTED_ATOMICALLY,
                    valid=False,
                    errors=validation.errors,
                    registration_ids=list(ticket.registration_ids),
                    committed_registration_ids=[],
                    fulfillment_ids=[],
                    reasons=["批签范围校验失败，整票拒绝（不部分兑现）"],
                )
                continue

            not_ready = []
            for rid in ticket.registration_ids:
                entry = entry_by_id.get(rid)
                if entry is None or not entry.claimable:
                    status_value = entry.status.value if entry else "missing_registration"
                    not_ready.append(f"{rid}: {status_value}")
            if not_ready:
                reasons = ["清单含不可领条目，按票整体阻断"] + not_ready
                outcomes[ticket.ticket_id] = TicketOutcome(
                    ticket_id=ticket.ticket_id,
                    grant_id=ticket.grant_id,
                    status=TOS.BLOCKED_NOT_CLAIMABLE,
                    valid=True,
                    errors=[],
                    registration_ids=list(ticket.registration_ids),
                    committed_registration_ids=[],
                    fulfillment_ids=[],
                    reasons=reasons,
                )
                continue
            admitted[ticket.ticket_id] = ticket
            outcomes[ticket.ticket_id] = TicketOutcome(
                ticket_id=ticket.ticket_id,
                grant_id=ticket.grant_id,
                status=TOS.NOT_COMMITTED,
                valid=True,
                errors=[],
                registration_ids=list(ticket.registration_ids),
                committed_registration_ids=[],
                fulfillment_ids=[],
            )

        options_by_reservation, coissue_conflicts, no_option_reasons = (
            self._build_options(reservations, admitted, entry_by_id)
        )

        reservation_by_id = {
            reservation.reservation_id: reservation for reservation in reservations
        }
        chosen = self._solve_max_complete(
            reservations, options_by_reservation, ticket_by_id
        )
        chosen_by_reservation = {option.reservation_id: option for option in chosen}

        fulfillments = [
            self._to_fulfillment(
                option, reservation_by_id[option.reservation_id]
            )
            for option in chosen
        ]

        conflicts = self._scan_conflicts(tickets, admitted, entry_by_id)
        conflicts.extend(coissue_conflicts)

        for conflict in conflicts:
            if conflict.kind in (ConflictKind.NUMBER_CONTENTION,
                                 ConflictKind.BATCH_PERMISSION_CONTENTION):
                winner_ticket = self._winner_ticket_for_conflict(conflict, chosen)
                if winner_ticket:
                    conflict.winner_ticket_id = winner_ticket
                    party_tickets = [
                        party.ticket_id
                        for party in conflict.parties
                        if party.ticket_id
                    ]
                    conflict.blocked_ticket_ids = [
                        tid for tid in party_tickets if tid != winner_ticket
                    ]
                    conflict.disposition = "committed_winner_recorded"
                else:
                    conflict.disposition = "open_unresolved"

        solo_cache: dict[str, bool] = {}
        for conflict in conflicts:
            if conflict.kind in (ConflictKind.NUMBER_CONTENTION,
                                 ConflictKind.BATCH_PERMISSION_CONTENTION):
                solo_flags = []
                for party in conflict.parties:
                    if not party.ticket_id:
                        continue
                    if party.ticket_id not in solo_cache:
                        solo_cache[party.ticket_id] = self._ticket_solo_feasible(
                            ticket_by_id[party.ticket_id], reservations
                        )
                    party.solo_feasible = solo_cache[party.ticket_id]
                    solo_flags.append(party.solo_feasible)
                conflict.solo_feasible = all(solo_flags) if solo_flags else None

        self._finalize_ticket_outcomes(
            tickets, outcomes, admitted, chosen, fulfillments, conflicts
        )

        unfulfilled = self._build_unfulfilled(
            reservations, chosen_by_reservation, options_by_reservation,
            no_option_reasons, conflicts, tickets, outcomes,
        )

        status_counts = {
            cabinet_id: cabinet.status_counts for cabinet_id, cabinet in lists.items()
        }
        metrics = {
            "cabinet_list_status_counts": status_counts,
            "registrations_total": self.ledger.count(),
            "tickets_total": len(tickets),
            "tickets_committed": sum(
                1 for outcome in outcomes.values()
                if outcome.status is TOS.COMMITTED
            ),
            "tickets_blocked_or_rejected": sum(
                1 for outcome in outcomes.values()
                if outcome.status in (
                    TOS.REJECTED_ATOMICALLY,
                    TOS.BLOCKED_NOT_CLAIMABLE,
                )
            ),
            "reservations_total": len(reservations),
            "reservations_fulfilled": len(fulfillments),
            "max_complete_reservations": len(fulfillments),
            "conflicts_total": len(conflicts),
            "conflicts_by_kind": self._count_conflict_kinds(conflicts),
            "allocation_units": sum(len(item.units) for item in fulfillments),
            "coissue_fulfillments": sum(
                1 for item in fulfillments if item.kind == "coissue"
            ),
        }

        plan_status = "ready_with_conflicts" if conflicts else "ready"
        return PlanResult(
            case_id=case_id,
            generated_at=self.clock,
            status=plan_status,
            lists=lists,
            ticket_outcomes=[outcomes[ticket.ticket_id] for ticket in tickets],
            fulfillments=fulfillments,
            unfulfilled=unfulfilled,
            conflicts=conflicts,
            metrics=metrics,
            legacy_comparison=legacy_comparison,
        )

    # ------------------------------------------------------------- options

    def _candidates_for(
        self,
        reservation: Reservation,
        admitted: dict[str, Ticket],
        entry_by_id: dict,
    ) -> list[_Candidate]:
        candidates: list[_Candidate] = []
        seen_registrations: set[str] = set()
        for ticket in admitted.values():
            grant = self.grants[ticket.grant_id]
            for rid in ticket.registration_ids:
                if rid in seen_registrations:
                    continue
                entry = entry_by_id.get(rid)
                if entry is None or not entry.claimable:
                    continue
                registration = self.ledger.registrations[rid]
                if registration.withdrawn:
                    continue
                if registration.edition_id != reservation.edition_id:
                    continue
                if registration.source_id not in grant.approved_sources:
                    continue
                if reservation.source_id is not None and (
                    registration.source_id != reservation.source_id
                ):
                    continue
                seen_registrations.add(rid)
                candidates.append(
                    _Candidate(
                        registration=registration, ticket=ticket, grant=grant
                    )
                )
        candidates.sort(
            key=lambda candidate: (
                candidate.grant.approved_sources.index(candidate.registration.source_id)
                if candidate.registration.source_id in candidate.grant.approved_sources
                else 999,
                candidate.registration.registered_at,
                candidate.registration.registration_id,
            )
        )
        return candidates

    def _build_options(
        self,
        reservations: list[Reservation],
        admitted: dict[str, Ticket],
        entry_by_id: dict,
    ) -> tuple[dict[str, list[_Option]], list[ConflictRecord], dict[str, str]]:
        options_by_reservation: dict[str, list[_Option]] = {}
        coissue_conflicts: list[ConflictRecord] = []
        no_option_reasons: dict[str, str] = {}

        for reservation in reservations:
            candidates = self._candidates_for(reservation, admitted, entry_by_id)
            if reservation.coissue:
                options, mismatch = self._build_coissue_options(
                    reservation, candidates
                )
                options_by_reservation[reservation.reservation_id] = options
                if mismatch is not None:
                    coissue_conflicts.append(mismatch)
                if not options:
                    no_option_reasons[reservation.reservation_id] = (
                        mismatch.detail if mismatch else "no lawful co-issue pair"
                    )
                continue

            quantity = max(1, reservation.quantity)
            options: list[_Option] = []
            if quantity == 1:
                any_choice = (
                    reservation.source_id is None
                    and get_policy(self.policies, reservation.library_id).source_selection
                    == "any_approved"
                    and len({candidate.registration.source_id for candidate in candidates}) > 1
                )
                for candidate in candidates:
                    inspection = self.ledger.inspection(candidate.registration.registration_id)
                    unit = self._to_unit(candidate.registration)
                    options.append(
                        _Option(
                            reservation_id=reservation.reservation_id,
                            kind="source_choice" if any_choice else "single",
                            units=[unit],
                            reg_ids=(candidate.registration.registration_id,),
                            class_claims=(inspection.canonical_key or "",),
                            ticket_ids=(candidate.ticket.ticket_id,),
                            grant_ids=(candidate.grant.grant_id,),
                            exclusive_grants=(
                                (candidate.grant.grant_id,)
                                if candidate.grant.exclusive_whole_batch
                                else ()
                            ),
                            source_id=candidate.registration.source_id,
                            coissue_group_id=None,
                        )
                    )
            else:
                for combo in combinations(candidates, quantity):
                    inspections = [
                        self.ledger.inspection(candidate.registration.registration_id)
                        for candidate in combo
                    ]
                    class_keys = [item.canonical_key for item in inspections]
                    if len(set(class_keys)) != len(class_keys):
                        continue
                    ticket_ids = tuple(
                        sorted({candidate.ticket.ticket_id for candidate in combo})
                    )
                    grant_ids = tuple(
                        sorted({candidate.grant.grant_id for candidate in combo})
                    )
                    exclusive = tuple(
                        gid
                        for gid in grant_ids
                        if self.grants[gid].exclusive_whole_batch
                    )
                    options.append(
                        _Option(
                            reservation_id=reservation.reservation_id,
                            kind="single",
                            units=[self._to_unit(candidate.registration) for candidate in combo],
                            reg_ids=tuple(
                                candidate.registration.registration_id for candidate in combo
                            ),
                            class_claims=tuple(class_keys),
                            ticket_ids=ticket_ids,
                            grant_ids=grant_ids,
                            exclusive_grants=exclusive,
                            source_id=combo[0].registration.source_id,
                            coissue_group_id=None,
                        )
                    )
            options.sort(key=lambda option: option.signature())
            options_by_reservation[reservation.reservation_id] = options
            if not options:
                no_option_reasons[reservation.reservation_id] = (
                    f"no common-legal supply for edition {reservation.edition_id} "
                    f"(quantity {quantity}) under enabled approved tickets"
                )
        return options_by_reservation, coissue_conflicts, no_option_reasons

    def _build_coissue_options(
        self, reservation: Reservation, candidates: list[_Candidate]
    ) -> tuple[list[_Option], ConflictRecord | None]:
        options: list[_Option] = []
        mismatch_pair: tuple[_Candidate, _Candidate, str] | None = None

        by_ticket: dict[str, list[_Candidate]] = {}
        for candidate in candidates:
            by_ticket.setdefault(candidate.ticket.ticket_id, []).append(candidate)

        for ticket_id, ticket_candidates in by_ticket.items():
            ticket = ticket_candidates[0].ticket
            grant = ticket_candidates[0].grant
            for first, second in combinations(ticket_candidates, 2):
                first_inspection = self.ledger.inspection(
                    first.registration.registration_id
                )
                second_inspection = self.ledger.inspection(
                    second.registration.registration_id
                )
                convertible = are_mutually_convertible(first_inspection, second_inspection)
                same_source = (
                    first.registration.source_id == second.registration.source_id
                )
                signer_match = (
                    same_source
                    and first.registration.source_id == grant.signing_source_id
                )
                if convertible and same_source and signer_match:
                    ordered = sorted(
                        (first, second),
                        key=lambda candidate: (
                            self.ledger.inspection(
                                candidate.registration.registration_id
                            ).generation.value
                            if self.ledger.inspection(
                                candidate.registration.registration_id
                            ).generation
                            else "",
                            candidate.registration.registration_id,
                        ),
                    )
                    canonical = first_inspection.canonical_key or ""
                    group_id = f"CO-{reservation.reservation_id}-{canonical[:10]}"
                    options.append(
                        _Option(
                            reservation_id=reservation.reservation_id,
                            kind="coissue",
                            units=[
                                self._to_unit(ordered[0].registration),
                                self._to_unit(ordered[1].registration),
                            ],
                            reg_ids=(
                                ordered[0].registration.registration_id,
                                ordered[1].registration.registration_id,
                            ),
                            class_claims=(canonical,),
                            ticket_ids=(ticket_id,),
                            grant_ids=(grant.grant_id,),
                            exclusive_grants=(
                                (grant.grant_id,)
                                if grant.exclusive_whole_batch
                                else ()
                            ),
                            source_id=first.registration.source_id,
                            coissue_group_id=group_id,
                        )
                    )
                elif convertible and mismatch_pair is None:
                    if not same_source:
                        reason = (
                            f"旧新号虽互转（类 {first_inspection.canonical_key}），"
                            f"但两登记来源 {first.registration.source_id} 与 "
                            f"{second.registration.source_id} 不一致"
                        )
                    elif not signer_match:
                        reason = (
                            f"旧新号来源 {first.registration.source_id} 与批签签源 "
                            f"{grant.signing_source_id} 身份不合"
                        )
                    else:
                        reason = "co-issue rule not satisfied"
                    mismatch_pair = (first, second, reason)

        options.sort(key=lambda option: option.signature())
        mismatch_record = None
        if not options and mismatch_pair is not None:
            first, second, reason = mismatch_pair
            resource = (
                self.ledger.inspection(first.registration.registration_id).canonical_key
                or "unknown-number-class"
            )
            parties = [
                self._party_from_candidate(first),
                self._party_from_candidate(second),
            ]
            mismatch_record = ConflictRecord(
                conflict_id=f"CF-COISSUE-{reservation.reservation_id}",
                kind=ConflictKind.COISSUE_IDENTITY_MISMATCH,
                resource=resource,
                detail=(
                    f"预约 {reservation.reservation_id}（书版 {reservation.edition_id}）"
                    f"申请旧新号合发；{reason}；按规则拒绝合发。"
                ),
                parties=parties,
                created_at=self.clock,
                disposition="refused",
            )
        return options, mismatch_record

    # ------------------------------------------------------------- solver

    def _solve_max_complete(
        self,
        reservations: list[Reservation],
        options_by_reservation: dict[str, list[_Option]],
        ticket_by_id: dict[str, Ticket],
    ) -> list[_Option]:
        order = sorted(
            reservations,
            key=lambda reservation: (
                len(options_by_reservation.get(reservation.reservation_id, ())),
                reservation.reservation_id,
            ),
        )
        best: list[_Option] = []
        best_key: tuple | None = None
        best_score = -1
        state = _SearchState()

        def tie_key(selection: list[_Option]) -> tuple:
            return tuple(sorted(option.signature() for option in selection))

        def feasible(option: _Option) -> bool:
            if any(rid in state.used_regs for rid in option.reg_ids):
                return False
            if any(key and key in state.used_classes for key in option.class_claims):
                return False
            if any(gid in state.used_exclusive_grants for gid in option.exclusive_grants):
                return False
            return True

        def apply(option: _Option) -> None:
            state.used_regs.update(option.reg_ids)
            state.used_classes.update(key for key in option.class_claims if key)
            state.used_exclusive_grants.update(option.exclusive_grants)
            for ticket_id in option.ticket_ids:
                bucket = state.consumed_by_ticket.setdefault(ticket_id, set())
                ticket = ticket_by_id.get(ticket_id)
                manifest = set(ticket.registration_ids) if ticket else set(option.reg_ids)
                bucket.update(rid for rid in option.reg_ids if rid in manifest)
            state.chosen.append(option)

        def revert(option: _Option) -> None:
            for rid in option.reg_ids:
                state.used_regs.discard(rid)
            for key in option.class_claims:
                if key:
                    state.used_classes.discard(key)
            for gid in option.exclusive_grants:
                state.used_exclusive_grants.discard(gid)
            for ticket_id in option.ticket_ids:
                bucket = state.consumed_by_ticket.get(ticket_id)
                if bucket is not None:
                    ticket = ticket_by_id.get(ticket_id)
                    manifest = set(ticket.registration_ids) if ticket else set(option.reg_ids)
                    for rid in option.reg_ids:
                        if rid in manifest:
                            bucket.discard(rid)
                    if not bucket:
                        state.consumed_by_ticket.pop(ticket_id, None)
            state.chosen.pop()

        def ticket_closure_ok() -> bool:
            for ticket_id, consumed in state.consumed_by_ticket.items():
                ticket = ticket_by_id.get(ticket_id)
                if ticket is None:
                    continue
                manifest = set(ticket.registration_ids)
                if consumed and not manifest.issubset(state.used_regs):
                    return False
            return True

        def search(index: int, score: int) -> None:
            nonlocal best, best_key, best_score
            if score + (len(order) - index) < best_score:
                return
            if index == len(order):
                if not ticket_closure_ok():
                    return
                key = tie_key(state.chosen)
                if score > best_score or (
                    score == best_score and (best_key is None or key < best_key)
                ):
                    best_score = score
                    best_key = key
                    best = list(state.chosen)
                return

            reservation = order[index]
            for option in options_by_reservation.get(reservation.reservation_id, ()):
                if not feasible(option):
                    continue
                apply(option)
                search(index + 1, score + 1)
                revert(option)
            search(index + 1, score)

        search(0, 0)
        return best

    # ----------------------------------------------------------- conflicts

    def _scan_conflicts(
        self,
        tickets: list[Ticket],
        admitted: dict[str, Ticket],
        entry_by_id: dict,
    ) -> list[ConflictRecord]:
        records: list[ConflictRecord] = []
        active = [ticket for ticket in tickets if ticket.status != "withdrawn"]

        # Edition conflicts from the reopened lists (class claimed by >1 edition).
        edition_classes: dict[str, list] = {}
        for entry in entry_by_id.values():
            if entry.status.value == "edition_conflict" and entry.canonical_key:
                edition_classes.setdefault(entry.canonical_key, []).append(entry)
        for index, (canonical, entries) in enumerate(sorted(edition_classes.items()), 1):
            edition_ids = sorted({entry.edition_id for entry in entries})
            parties = [self._party_from_entry(entry, tickets) for entry in entries]
            publisher_literals = sorted({entry.publisher_literal for entry in entries})
            records.append(
                ConflictRecord(
                    conflict_id=f"CF-EDITION-{index:03d}",
                    kind=ConflictKind.EDITION_CONFLICT,
                    resource=canonical,
                    detail=(
                        f"合法号类 {canonical}（ISBN-10 与其 978-13 互转等价）被 "
                        f"{len(edition_ids)} 个稳定书版登记：{edition_ids}；"
                        f"出版者字面相同（{publisher_literals}）不构成同一书版证据。"
                        "该号类下全部条目标记书版冲突，不进入共同合法名单。"
                    ),
                    parties=parties,
                    created_at=self.clock,
                    disposition="blocked_in_lists",
                )
            )

        # Same-edition number-class contention across distinct tickets.
        class_to_tickets: dict[str, dict[str, ConflictParty]] = {}
        for ticket in active:
            if ticket.ticket_id not in admitted:
                continue
            classes_for_ticket: dict[str, list[str]] = {}
            for rid in ticket.registration_ids:
                entry = entry_by_id.get(rid)
                if entry is None or not entry.claimable or not entry.canonical_key:
                    continue
                if len(entry.conflict_edition_ids) > 1:
                    continue
                classes_for_ticket.setdefault(entry.canonical_key, []).append(rid)
            for canonical, rids in classes_for_ticket.items():
                group = class_to_tickets.setdefault(canonical, {})
                group[ticket.ticket_id] = self._party_from_ticket(
                    ticket, rids, entry_by_id
                )

        conflict_index = 0
        for canonical, party_map in sorted(class_to_tickets.items()):
            ticket_ids = sorted(party_map)
            if len(ticket_ids) < 2:
                continue
            if self._same_choice_group([
                next(ticket for ticket in active if ticket.ticket_id == tid)
                for tid in ticket_ids
            ]):
                continue
            conflict_index += 1
            records.append(
                ConflictRecord(
                    conflict_id=f"CF-NUMBER-{conflict_index:03d}",
                    kind=ConflictKind.NUMBER_CONTENTION,
                    resource=canonical,
                    detail=(
                        f"号类 {canonical} 同时出现在 {len(ticket_ids)} 张可办票 "
                        f"{ticket_ids} 的清单中；各票单独办理均可兑现，联合兑现会"
                        "争用同一合法编号身份，登记为实际相冲。"
                    ),
                    parties=[party_map[tid] for tid in ticket_ids],
                    created_at=self.clock,
                    disposition="registered",
                )
            )

        # Exclusive whole-batch permission contention.
        grant_to_tickets: dict[str, list[Ticket]] = {}
        for ticket in active:
            if ticket.ticket_id not in admitted:
                continue
            grant = self.grants.get(ticket.grant_id)
            if grant is not None and grant.exclusive_whole_batch:
                grant_to_tickets.setdefault(grant.grant_id, []).append(ticket)
        grant_index = 0
        for grant_id, group_tickets in sorted(grant_to_tickets.items()):
            ticket_ids = sorted(ticket.ticket_id for ticket in group_tickets)
            if len(ticket_ids) < 2:
                continue
            if self._same_choice_group(group_tickets):
                continue
            grant_index += 1
            parties = [
                self._party_from_ticket(
                    ticket,
                    list(ticket.registration_ids),
                    entry_by_id,
                    include_non_ready=True,
                )
                for ticket in sorted(group_tickets, key=lambda item: item.ticket_id)
            ]
            records.append(
                ConflictRecord(
                    conflict_id=f"CF-GRANT-{grant_index:03d}",
                    kind=ConflictKind.BATCH_PERMISSION_CONTENTION,
                    resource=grant_id,
                    detail=(
                        f"批签 {grant_id} 是单一整批许可（exclusive_whole_batch），"
                        f"同时被 {len(ticket_ids)} 张票 {ticket_ids} 启用；各票单独"
                        "使用均可办，联合启用争用同一份整批许可，登记为实际相冲。"
                    ),
                    parties=parties,
                    created_at=self.clock,
                    disposition="registered",
                )
            )

        records.sort(key=lambda record: record.conflict_id)
        return records

    @staticmethod
    def _same_choice_group(tickets: list[Ticket]) -> bool:
        groups = {ticket.choice_group_id for ticket in tickets if ticket.choice_group_id}
        return len(groups) == 1 and all(
            ticket.choice_group_id is not None for ticket in tickets
        )

    def _winner_ticket_for_conflict(
        self, conflict: ConflictRecord, chosen: list[_Option]
    ) -> str | None:
        if conflict.kind is ConflictKind.NUMBER_CONTENTION:
            for option in chosen:
                if conflict.resource in option.class_claims and option.ticket_ids:
                    return option.ticket_ids[0]
        elif conflict.kind is ConflictKind.BATCH_PERMISSION_CONTENTION:
            for option in chosen:
                if conflict.resource in option.exclusive_grants and option.ticket_ids:
                    return option.ticket_ids[0]
        return None

    def _ticket_solo_feasible(
        self, ticket: Ticket, reservations: list[Reservation]
    ) -> bool:
        anchored = [
            reservation
            for reservation in reservations
            if reservation.reservation_id == ticket.fulfills_reservation_id
        ]
        solo = self.plan(
            [ticket], anchored or reservations, case_id=f"solo-{ticket.ticket_id}"
        )
        return any(
            fulfillment.ticket_id == ticket.ticket_id
            for fulfillment in solo.fulfillments
        )

    # ------------------------------------------------------------- outcomes

    def _finalize_ticket_outcomes(
        self,
        tickets: list[Ticket],
        outcomes: dict[str, TicketOutcome],
        admitted: dict[str, Ticket],
        chosen: list[_Option],
        fulfillments: list[Fulfillment],
        conflicts: list[ConflictRecord],
    ) -> None:
        consumed_by_ticket: dict[str, set[str]] = {}
        fulfillment_ids_by_ticket: dict[str, list[str]] = {}
        for fulfillment in fulfillments:
            consumed_by_ticket.setdefault(fulfillment.ticket_id, set()).update(
                unit.registration_id for unit in fulfillment.units
            )
            fulfillment_ids_by_ticket.setdefault(fulfillment.ticket_id, []).append(
                f"FUL-{fulfillment.reservation_id}"
            )

        blocked_by_conflict: dict[str, str] = {}
        for conflict in conflicts:
            if conflict.kind in (ConflictKind.NUMBER_CONTENTION,
                                 ConflictKind.BATCH_PERMISSION_CONTENTION):
                for tid in conflict.blocked_ticket_ids:
                    blocked_by_conflict[tid] = conflict.conflict_id

        for ticket in tickets:
            outcome = outcomes[ticket.ticket_id]
            if outcome.status in (
                TOS.WITHDRAWN,
                TOS.REJECTED_ATOMICALLY,
                TOS.BLOCKED_NOT_CLAIMABLE,
            ):
                continue
            consumed = consumed_by_ticket.get(ticket.ticket_id, set())
            outcome.committed_registration_ids = sorted(consumed)
            outcome.fulfillment_ids = fulfillment_ids_by_ticket.get(
                ticket.ticket_id, []
            )
            manifest = set(ticket.registration_ids)
            if manifest <= consumed:
                outcome.status = TOS.COMMITTED
                continue
            if ticket.ticket_id in blocked_by_conflict:
                outcome.status = TOS.DEFERRED_CONFLICT
                outcome.reasons.append(
                    f"联合计划中在冲突 {blocked_by_conflict[ticket.ticket_id]} "
                    "里让位于最大完整预约方案，票整体延后"
                )
                continue
            group = ticket.choice_group_id
            group_alternative_committed = bool(group) and any(
                sibling.ticket_id != ticket.ticket_id
                and sibling.choice_group_id == group
                and set(sibling.registration_ids)
                <= consumed_by_ticket.get(sibling.ticket_id, set())
                for sibling in tickets
            )
            if group_alternative_committed:
                outcome.status = TOS.ALTERNATIVE_NOT_SELECTED
                outcome.reasons.append(
                    f"馆方允许在获准来源中选其一；同选择组 {group} "
                    "已选定其他来源票兑现"
                )
            else:
                outcome.status = TOS.NOT_COMMITTED
                outcome.reasons.append("当前预约集合未要求兑现本票清单")

    def _build_unfulfilled(
        self,
        reservations: list[Reservation],
        chosen_by_reservation: dict[str, _Option],
        options_by_reservation: dict[str, list[_Option]],
        no_option_reasons: dict[str, str],
        conflicts: list[ConflictRecord],
        tickets: list[Ticket],
        outcomes: dict[str, TicketOutcome],
    ) -> list[UnfulfilledReservation]:
        result: list[UnfulfilledReservation] = []
        anchored_outcomes: dict[str, list[TicketOutcome]] = {}
        for ticket in tickets:
            if ticket.fulfills_reservation_id:
                anchored_outcomes.setdefault(
                    ticket.fulfills_reservation_id, []
                ).append(outcomes[ticket.ticket_id])

        for reservation in reservations:
            if reservation.reservation_id in chosen_by_reservation:
                continue

            anchored = anchored_outcomes.get(reservation.reservation_id, [])
            blocked = [
                outcome for outcome in anchored
                if outcome.status
                in (TOS.REJECTED_ATOMICALLY, TOS.BLOCKED_NOT_CLAIMABLE,
                    TOS.DEFERRED_CONFLICT, TOS.WITHDRAWN)
            ]
            if blocked:
                outcome = blocked[0]
                if outcome.status is TOS.REJECTED_ATOMICALLY:
                    code = "ticket_rejected_scope"
                    reason = (
                        f"关联票 {outcome.ticket_id} 未通过批签范围校验，整票拒绝："
                        + "；".join(outcome.errors)
                    )
                elif outcome.status is TOS.BLOCKED_NOT_CLAIMABLE:
                    code = "ticket_blocked_not_claimable"
                    item_details = "；".join(outcome.reasons[1:]) or "清单含不可领条目"
                    reason = (
                        f"关联票 {outcome.ticket_id} 清单含不可领条目，按票整体阻断："
                        + item_details
                    )
                elif outcome.status is TOS.WITHDRAWN:
                    code = "ticket_withdrawn"
                    reason = f"关联票 {outcome.ticket_id} 已撤票，其书与预约已回退"
                else:
                    code = "contention_maximum_plan"
                    reason = (
                        f"关联票 {outcome.ticket_id} 在实际相冲中让位于最大完整预约方案："
                        + "；".join(outcome.reasons)
                    )
                result.append(UnfulfilledReservation(
                    reservation_id=reservation.reservation_id,
                    library_id=reservation.library_id,
                    edition_id=reservation.edition_id,
                    reason=reason, reason_code=code,
                ))
                continue

            if reservation.reservation_id in no_option_reasons:
                code = (
                    "coissue_identity_mismatch"
                    if reservation.coissue else "no_legal_supply"
                )
                result.append(
                    UnfulfilledReservation(
                        reservation_id=reservation.reservation_id,
                        library_id=reservation.library_id,
                        edition_id=reservation.edition_id,
                        reason=no_option_reasons[reservation.reservation_id],
                        reason_code=code,
                    )
                )
                continue
            options = options_by_reservation.get(reservation.reservation_id, [])
            if not options:
                result.append(
                    UnfulfilledReservation(
                        reservation_id=reservation.reservation_id,
                        library_id=reservation.library_id,
                        edition_id=reservation.edition_id,
                        reason=f"共同合法名单中没有书版 {reservation.edition_id} 的可用登记",
                        reason_code="no_legal_supply",
                    )
                )
            else:
                result.append(
                    UnfulfilledReservation(
                        reservation_id=reservation.reservation_id,
                        library_id=reservation.library_id,
                        edition_id=reservation.edition_id,
                        reason=(
                            "存在合法候选但联合资源（同一编号号类或整批许可）"
                            "只能支撑更多/等数完整预约，本预约未进入最大完整方案"
                        ),
                        reason_code="contention_maximum_plan",
                    )
                )
        return result

    # ------------------------------------------------------------- withdrawal

    def withdraw_ticket(
        self,
        ticket_id: str,
        tickets: dict[str, Ticket],
        plan: PlanResult,
        memory_probe: dict | None = None,
    ) -> WithdrawalResult:
        """Withdraw one ticket and reverse exactly its books and reservations.

        Uses only the ticket index and the in-memory plan; the 50,000 unrelated
        catalog records are never read on this path.
        """
        ticket = tickets[ticket_id]
        before_counters = self.ledger.counters.as_dict()
        closure_ids = self.ledger.registration_ids_for_ticket(ticket_id)
        affected_fulfillments = [
            fulfillment
            for fulfillment in plan.fulfillments
            if fulfillment.ticket_id == ticket_id
        ]
        released_fulfillment_ids = [
            f"FUL-{fulfillment.reservation_id}"
            for fulfillment in affected_fulfillments
        ]
        reverted_reservation_ids = sorted(
            {fulfillment.reservation_id for fulfillment in affected_fulfillments}
        )

        ticket.status = "withdrawn"
        for registration_id in closure_ids:
            registration = self.ledger.get(registration_id)
            registration.withdrawn = True

        after_counters = self.ledger.counters.as_dict()
        counter_delta = {
            key: after_counters[key] - before_counters[key]
            for key in before_counters
        }
        untouched_ticket_ids = sorted(
            tid for tid in tickets if tid != ticket_id
        )
        return WithdrawalResult(
            ticket_id=ticket_id,
            withdrawn_at=self.clock,
            affected_registration_ids=closure_ids,
            reverted_reservation_ids=reverted_reservation_ids,
            released_fulfillment_ids=released_fulfillment_ids,
            affected_ticket_ids=[ticket_id],
            untouched_ticket_ids=untouched_ticket_ids,
            unrelated_catalog_size=self.ledger.unrelated_count(),
            read_counters=counter_delta,
            unrelated_records_inspected=counter_delta["unrelated_inspected"],
            full_scans=counter_delta["scans"],
            memory_probe=memory_probe,
            plan_after_summary={},
        )

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _to_unit(registration: Registration) -> AllocationUnit:
        inspection = inspect_number(registration.raw_number)
        return AllocationUnit(
            registration_id=registration.registration_id,
            cabinet_id=registration.cabinet_id,
            raw_number=registration.raw_number,
            compact=inspection.compact or registration.raw_number,
            canonical_key=inspection.canonical_key or "",
            isbn_generation=inspection.generation.value if inspection.generation else "",
            source_id=registration.source_id,
            edition_id=registration.edition_id,
        )

    def _to_fulfillment(
        self, option: _Option, reservation: Reservation
    ) -> Fulfillment:
        return Fulfillment(
            reservation_id=option.reservation_id,
            library_id=reservation.library_id,
            edition_id=reservation.edition_id,
            kind=option.kind,
            ticket_id=option.ticket_ids[0],
            grant_id=option.grant_ids[0],
            selected_source_id=option.source_id,
            coissue_group_id=option.coissue_group_id,
            units=option.units,
            complete=True,
        )

    def _party_from_candidate(self, candidate: _Candidate) -> ConflictParty:
        inspection = self.ledger.inspection(candidate.registration.registration_id)
        return ConflictParty(
            ticket_id=candidate.ticket.ticket_id,
            registration_ids=[candidate.registration.registration_id],
            source_ids=[candidate.registration.source_id],
            edition_ids=[candidate.registration.edition_id],
            numbers=[candidate.registration.raw_number],
            cabinet_ids=[candidate.registration.cabinet_id],
        )

    def _party_from_entry(self, entry, tickets: list[Ticket]) -> ConflictParty:
        ticket_id = entry.ticket_id
        return ConflictParty(
            ticket_id=ticket_id,
            registration_ids=[entry.registration_id],
            source_ids=[entry.source_id],
            edition_ids=[entry.edition_id],
            numbers=[entry.raw_number],
            cabinet_ids=[entry.cabinet_id],
        )

    def _party_from_ticket(
        self,
        ticket: Ticket,
        registration_ids: list[str],
        entry_by_id: dict,
        include_non_ready: bool = False,
    ) -> ConflictParty:
        registrations = [
            self.ledger.registrations[rid]
            for rid in registration_ids
            if rid in self.ledger.registrations
        ]
        numbers = [registration.raw_number for registration in registrations]
        return ConflictParty(
            ticket_id=ticket.ticket_id,
            registration_ids=list(registration_ids),
            source_ids=sorted({registration.source_id for registration in registrations}),
            edition_ids=sorted({registration.edition_id for registration in registrations}),
            numbers=numbers,
            cabinet_ids=sorted({registration.cabinet_id for registration in registrations}),
        )

    @staticmethod
    def _count_conflict_kinds(conflicts: list[ConflictRecord]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for conflict in conflicts:
            key = conflict.kind.value if isinstance(conflict.kind, ConflictKind) else str(conflict.kind)
            counts[key] = counts.get(key, 0) + 1
        return counts
