"""Cents-exact reconciliation of payer 835 remittances against bank deposits.

All money is integer cents. BPR dollars are converted exactly through
``Decimal`` so binary float artifacts never reach the ledger. A BPR amount
that cannot be read is an error, never a zero.

Matching between bank deposits and 835 payments uses an externally supplied
trace table; the parser's (optional) structured TRN segment is not required.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from itertools import product
from typing import Dict, Optional, Sequence, Tuple

from edi_835_parser import parse


class ReconciliationError(Exception):
    """Base error for reconciliation failures."""


class MissingBprAmount(ReconciliationError):
    """The 835 has no readable BPR amount; never treat the gap as zero."""


class InfeasiblePlan(ReconciliationError):
    """No fee allocation satisfies the real deposit and the signed allowances."""

    def __init__(self, message: str, evidence: dict):
        super().__init__(message)
        self.evidence = evidence


def dollars_to_cents(value) -> int:
    """Exact dollars -> cents conversion; refuses unreadable or sub-cent values."""
    if value is None:
        raise MissingBprAmount('BPR amount is missing; refusing to treat it as 0')
    cents = Decimal(str(value)) * 100
    if cents != cents.to_integral_value():
        raise ReconciliationError(f'amount {value!r} is not expressible in whole cents')
    return int(cents)


@dataclass(frozen=True)
class Remittance:
    """One payer 835 payment, identified by its original occurrence number."""
    origin_id: str
    trace: str
    bpr_cents: int
    source_file: str


def load_remittance(path: str, origin_id: str, trace: str) -> Remittance:
    """Read the original BPR amount of one 835 file, in exact cents."""
    sets = parse(path)
    if len(sets) != 1:
        raise ReconciliationError(f'{path}: expected exactly one transaction set, got {len(sets)}')
    financial = sets.transaction_sets[0].financial_information
    if financial is None:
        raise MissingBprAmount(f'{path}: no BPR segment; refusing to treat the amount as 0')
    return Remittance(
        origin_id=origin_id,
        trace=trace,
        bpr_cents=dollars_to_cents(financial.amount_paid),
        source_file=path,
    )


@dataclass(frozen=True)
class FeeAllowance:
    """Signed-off permission to charge one fee type against one transaction.

    ``choices`` pins the permitted values discretely (e.g. (1, 2)); otherwise
    every integer in [minimum, maximum] is permitted.
    """
    fee_type: str
    minimum: int = 0
    maximum: int = 0
    choices: Optional[Tuple[int, ...]] = None

    def allowed_values(self) -> Tuple[int, ...]:
        if self.choices is not None:
            return tuple(sorted(set(self.choices)))
        return tuple(range(self.minimum, self.maximum + 1))


@dataclass(frozen=True)
class Allocation:
    """One settled line: net = original BPR - charged fee (sign preserved)."""
    origin_id: str
    trace: str
    bpr_cents: int
    fee_cents: int
    net_cents: int
    source_file: str


def _allowance_for(mapping: Dict[str, Tuple[FeeAllowance, ...]], origin_id: str,
                   fee_type: str) -> Tuple[int, ...]:
    for allowance in mapping.get(origin_id, ()):
        if allowance.fee_type == fee_type:
            return allowance.allowed_values()
    return (0,)


def _evidence(remittances: Sequence[Remittance], domains: Sequence[Tuple[int, ...]],
              fee_type: str, required_fee: int) -> dict:
    return {
        'fee_type': fee_type,
        'required_fee_cents': required_fee,
        'max_coverable_cents': sum(max(d) for d in domains),
        'transactions': [
            {
                'origin_id': rem.origin_id,
                'trace': rem.trace,
                'bpr_cents': rem.bpr_cents,
                'allowed_fee_cents': list(domain),
                'source_file': rem.source_file,
            }
            for rem, domain in zip(remittances, domains)
        ],
    }


def solve_fees(remittances: Sequence[Remittance],
               mapping: Dict[str, Tuple[FeeAllowance, ...]],
               deposit_cents: int,
               fee_type: str) -> Tuple[Allocation, ...]:
    """Allocate the real bank fee of one deposit across the mapped transactions.

    Objective: minimize the spread (max - min) of the positive nets; ties are
    broken by charging earlier transactions less. Refunds keep their business
    sign and join the net as-is (they carry no allowance, hence fee 0).
    Transactions absent from the mapping are never pulled in.
    """
    required_fee = sum(rem.bpr_cents for rem in remittances) - deposit_cents
    domains = [_allowance_for(mapping, rem.origin_id, fee_type) for rem in remittances]
    if required_fee < 0:
        raise InfeasiblePlan(
            f'deposit {deposit_cents} exceeds mapped receivables by {-required_fee} cents',
            _evidence(remittances, domains, fee_type, required_fee),
        )

    best = None
    for combo in product(*domains):
        if sum(combo) != required_fee:
            continue
        nets = [rem.bpr_cents - fee for rem, fee in zip(remittances, combo)]
        positive = [net for net in nets if net > 0]
        spread = max(positive) - min(positive) if positive else 0
        key = (spread, combo)
        if best is None or key < best[0]:
            best = (key, combo)

    if best is None:
        raise InfeasiblePlan(
            f'fee type {fee_type}: cannot cover the real fee of {required_fee} cents '
            f'(allowances cover at most {sum(max(d) for d in domains)} cents)',
            _evidence(remittances, domains, fee_type, required_fee),
        )

    return tuple(
        Allocation(
            origin_id=rem.origin_id,
            trace=rem.trace,
            bpr_cents=rem.bpr_cents,
            fee_cents=fee,
            net_cents=rem.bpr_cents - fee,
            source_file=rem.source_file,
        )
        for rem, fee in zip(remittances, best[1])
    )


@dataclass(frozen=True)
class FeeVoucher:
    """A bank fee voucher: a per-type, non-reusable total fee cap."""
    voucher_id: str
    fee_type: str
    total_cents: int


@dataclass(frozen=True)
class DepositGroup:
    """One bank deposit and the mapped transactions settled against it."""
    deposit_id: str
    trace: str
    deposit_cents: int
    remittances: Tuple[Remittance, ...]


def solve_global(groups: Sequence[DepositGroup],
                 mapping: Dict[str, Tuple[FeeAllowance, ...]],
                 voucher: FeeVoucher) -> Tuple[Allocation, ...]:
    """Allocate fees across deposit groups sharing one non-reusable voucher.

    The voucher's fee type may be charged only once in total across all
    groups. Objective: minimize the spread of all positive nets globally;
    ties are broken by charging earlier transactions less, in original
    transaction order.
    """
    all_rems = [rem for group in groups for rem in group.remittances]
    domains = [_allowance_for(mapping, rem.origin_id, voucher.fee_type) for rem in all_rems]
    required = [sum(rem.bpr_cents for rem in group.remittances) - group.deposit_cents
                for group in groups]

    evidence = _evidence(all_rems, domains, voucher.fee_type, sum(required))
    evidence.update({
        'voucher_id': voucher.voucher_id,
        'voucher_total_cents': voucher.total_cents,
        'required_per_group': {group.deposit_id: req for group, req in zip(groups, required)},
        'shortfall_cents': max(0, sum(required) - voucher.total_cents),
    })

    if any(req < 0 for req in required):
        raise InfeasiblePlan('a deposit exceeds its mapped receivables', evidence)

    best = None
    for combo in product(*domains):
        offset = 0
        group_ok = True
        for group, req in zip(groups, required):
            size = len(group.remittances)
            if sum(combo[offset:offset + size]) != req:
                group_ok = False
                break
            offset += size
        if not group_ok:
            continue
        if sum(combo) > voucher.total_cents:
            continue
        nets = [rem.bpr_cents - fee for rem, fee in zip(all_rems, combo)]
        positive = [net for net in nets if net > 0]
        spread = max(positive) - min(positive) if positive else 0
        key = (spread, combo)
        if best is None or key < best[0]:
            best = (key, combo)

    if best is None:
        raise InfeasiblePlan(
            f'voucher {voucher.voucher_id} ({voucher.fee_type}): groups need '
            f'{sum(required)} cents in total but the voucher covers only '
            f'{voucher.total_cents} cents (shortfall {sum(required) - voucher.total_cents})',
            evidence,
        )

    return tuple(
        Allocation(
            origin_id=rem.origin_id,
            trace=rem.trace,
            bpr_cents=rem.bpr_cents,
            fee_cents=fee,
            net_cents=rem.bpr_cents - fee,
            source_file=rem.source_file,
        )
        for rem, fee in zip(all_rems, best[1])
    )


class DepositStatus(Enum):
    CONFIRMED = 'confirmed'
    REVERSAL_PENDING = 'reversal_pending'
    REVERSED = 'reversed'


@dataclass(frozen=True)
class BprShare:
    """Cents of one original BPR attributed to a deposit (each cent only once)."""
    origin_id: str
    cents: int


@dataclass(frozen=True)
class FeeShare:
    """Fee cents a deposit holds against a voucher."""
    voucher_id: str
    fee_type: str
    cents: int


@dataclass
class DepositRecord:
    deposit_id: str
    trace: str
    amount_cents: int
    bpr_shares: Tuple[BprShare, ...] = ()
    fee_shares: Tuple[FeeShare, ...] = ()
    status: DepositStatus = DepositStatus.CONFIRMED


@dataclass(frozen=True)
class PlanVersion:
    """An immutable, readable snapshot of one published plan."""
    version: int
    action: str
    deposits: Tuple[DepositRecord, ...]
    note: str = ''


class Ledger:
    """Tracks deposits, voucher consumption and plan versions for one order.

    - A voucher's fee type is consumed at most once across live deposits.
    - Each cent of an original BPR is attributed at most once order-wide.
    - Reversal releases held shares only after an exact confirmation.
    - Replacement is atomic: a failed request publishes nothing.
    - Closed transactions are frozen; old versions stay readable.
    """

    def __init__(self, vouchers: Sequence[FeeVoucher], receivables: Dict[str, int]):
        self.vouchers = {v.voucher_id: v for v in vouchers}
        self.receivables = dict(receivables)
        self.deposits: Dict[str, DepositRecord] = {}
        self.versions: list = []
        self.closed_origins: set = set()

    def _live_deposits(self):
        return [d for d in self.deposits.values() if d.status != DepositStatus.REVERSED]

    def voucher_available(self, voucher_id: str) -> int:
        held = sum(share.cents
                   for deposit in self._live_deposits()
                   for share in deposit.fee_shares
                   if share.voucher_id == voucher_id)
        return self.vouchers[voucher_id].total_cents - held

    def attributed(self, origin_id: str) -> int:
        return sum(share.cents
                   for deposit in self._live_deposits()
                   for share in deposit.bpr_shares
                   if share.origin_id == origin_id)

    def _validate(self, deposit: DepositRecord):
        for share in deposit.bpr_shares:
            if share.origin_id in self.closed_origins:
                raise ReconciliationError(
                    f'transaction {share.origin_id} is closed and cannot be reallocated')
            if share.origin_id not in self.receivables:
                raise ReconciliationError(
                    f'transaction {share.origin_id} is not part of this order')
            if self.attributed(share.origin_id) + share.cents > self.receivables[share.origin_id]:
                raise ReconciliationError(
                    f'BPR cents of {share.origin_id} would be attributed more than once')
        for share in deposit.fee_shares:
            if share.cents > self.voucher_available(share.voucher_id):
                raise ReconciliationError(
                    f'voucher {share.voucher_id} ({share.fee_type}) can only be charged once: '
                    f'{share.cents} cents requested, '
                    f'{self.voucher_available(share.voucher_id)} available')
        bpr_total = sum(share.cents for share in deposit.bpr_shares)
        fee_total = sum(share.cents for share in deposit.fee_shares)
        if bpr_total - fee_total != deposit.amount_cents:
            raise ReconciliationError(
                f'deposit {deposit.deposit_id}: net {bpr_total - fee_total} does not match '
                f'the confirmed amount {deposit.amount_cents}')

    def _publish(self, action: str, note: str = '') -> PlanVersion:
        version = PlanVersion(
            version=len(self.versions) + 1,
            action=action,
            deposits=tuple(
                DepositRecord(d.deposit_id, d.trace, d.amount_cents, d.bpr_shares,
                              d.fee_shares, d.status)
                for d in self.deposits.values()
            ),
            note=note,
        )
        self.versions.append(version)
        return version

    def book(self, deposit: DepositRecord) -> PlanVersion:
        self._validate(deposit)
        self.deposits[deposit.deposit_id] = deposit
        return self._publish(f'book {deposit.deposit_id}')

    def request_reversal(self, deposit_id: str):
        deposit = self.deposits[deposit_id]
        if deposit.status != DepositStatus.CONFIRMED:
            raise ReconciliationError(f'{deposit_id} is not a confirmed deposit')
        deposit.status = DepositStatus.REVERSAL_PENDING
        self._publish(f'reversal requested for {deposit_id}',
                      note='shares stay held until exact confirmation')

    def confirm_reversal(self, deposit_id: str, trace: str, amount_cents: int) -> PlanVersion:
        deposit = self.deposits[deposit_id]
        if deposit.status != DepositStatus.REVERSAL_PENDING:
            raise ReconciliationError(f'{deposit_id} has no pending reversal')
        if deposit.trace != trace or deposit.amount_cents != amount_cents:
            raise ReconciliationError(
                f'reversal confirmation for {deposit_id} does not match the original '
                f'trace/amount exactly; shares stay held')
        deposit.status = DepositStatus.REVERSED
        return self._publish(f'reversal confirmed for {deposit_id}',
                             note='held voucher and BPR shares released')

    def close(self, origin_id: str):
        self.closed_origins.add(origin_id)

    def replace(self, reversed_id: str,
                new_deposits: Sequence[DepositRecord]) -> PlanVersion:
        predecessor = self.deposits[reversed_id]
        if predecessor.status != DepositStatus.REVERSED:
            raise ReconciliationError(f'{reversed_id} is not a reversed deposit')
        if sum(d.amount_cents for d in new_deposits) != predecessor.amount_cents:
            raise ReconciliationError(
                'replacement installments must sum to the reversed amount exactly')

        snapshot = dict(self.deposits)
        try:
            del self.deposits[reversed_id]
            for deposit in new_deposits:
                self._validate(deposit)
                self.deposits[deposit.deposit_id] = deposit
        except Exception:
            self.deposits = snapshot
            raise ReconciliationError(
                'replacement rejected; no partial plan was published') from None

        return self._publish(
            f'{reversed_id} replaced by '
            + ', '.join(d.deposit_id for d in new_deposits))
