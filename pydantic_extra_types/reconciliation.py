"""Versioned ledger reconciliation built on the two ISO 4217 readings.

The reconciliation desk has two intake gates, mirroring the two currency
types shipped in :mod:`pydantic_extra_types.currency_code`:

* :class:`~pydantic_extra_types.currency_code.Currency` only accepts regular
  settlement currencies and backs the cash gate for money actually paid;
* :class:`~pydantic_extra_types.currency_code.ISO4217` additionally accepts
  precious-metal, bond and testing codes and backs the voucher gate for
  partner credentials.

Pricing rules are supplied by the caller together with the original accounts.
Nothing is fetched from a live standard, so a reversal arriving the next day
is still interpreted under the rule version of the bill it reverses. Every
amount is kept as an exact :class:`~decimal.Decimal` together with the literal
text written on the document: ``10.50`` and ``10.5`` compare as the same
amount while both original spellings remain traceable.

```py
from decimal import Decimal

from pydantic_extra_types.reconciliation import (
    CashEntry,
    Reconciler,
    Rulebook,
    PricingRule,
)

rulebook = Rulebook(
    rules=(
        PricingRule(rule_id='USD-V1', instrument='USD', version='v1', min_unit=Decimal('0.05')),
        PricingRule(rule_id='USD-V2', instrument='USD', version='v2', min_unit=Decimal('0.01')),
    )
)
entry = CashEntry(
    entry_id='bill-1',
    business_no='biz-1',
    instrument='USD',
    amount='3.02',
    rule_version='v2',
    pricing_rule='USD-V2',
)
report = Reconciler(rulebook).reconcile([entry])
print(report.results[0].disposition)
# > Disposition.READY
```
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from enum import Enum
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from pydantic_extra_types.currency_code import Currency, ISO4217

__all__ = [
    'CashEntry',
    'Disposition',
    'GroupSummary',
    'LedgerEntry',
    'PricingRule',
    'ReconciliationReport',
    'ReconciliationResult',
    'Reconciler',
    'Rulebook',
    'VoucherEntry',
    'Warehouse',
    'is_amount_aligned',
]


def is_amount_aligned(amount: Decimal, min_unit: Decimal) -> bool:
    """Return whether ``amount`` is an exact whole multiple of ``min_unit``.

    Args:
        amount: The amount declared on a document.
        min_unit: The smallest step allowed by a pricing rule version.

    Returns:
        ``True`` when the amount can be represented as a whole number of
        minimum units, ``False`` otherwise.
    """
    with localcontext() as ctx:
        ctx.prec = 40
        steps = amount / min_unit
        return steps == steps.to_integral_value()


class PricingRule(BaseModel):
    """One pricing rule version for an instrument, supplied with the accounts."""

    model_config = ConfigDict(frozen=True)

    rule_id: str = Field(min_length=1)
    instrument: ISO4217
    version: str = Field(min_length=1)
    min_unit: Decimal = Field(gt=0)


class Rulebook(BaseModel):
    """The caller-supplied table of pricing rule versions.

    The desk never looks up the current standard online; at most one rule may
    exist for each ``(instrument, version)`` pair.
    """

    model_config = ConfigDict(frozen=True)

    rules: tuple[PricingRule, ...]

    @model_validator(mode='after')
    def _reject_duplicate_rules(self) -> Rulebook:
        keys = [(rule.instrument, rule.version) for rule in self.rules]
        if len(keys) != len(set(keys)):
            raise PydanticCustomError(
                'rulebook_conflict',
                'The rulebook declares more than one rule for the same instrument and rule version.',
            )
        return self

    def rule_for(self, instrument: str, version: str) -> PricingRule | None:
        """Return the rule for ``instrument`` at ``version`` if it was supplied."""
        for rule in self.rules:
            if rule.instrument == instrument and rule.version == version:
                return rule
        return None


class LedgerEntry(BaseModel):
    """A document presented to the desk, with its exact amount and original spelling."""

    model_config = ConfigDict(frozen=True)

    entry_id: str = Field(min_length=1)
    business_no: str = Field(min_length=1)
    instrument: str
    amount: Decimal
    amount_text: str = Field(min_length=1)
    rule_version: str = Field(min_length=1)
    pricing_rule: str = Field(min_length=1)
    reversal_of: str | None = None

    @model_validator(mode='before')
    @classmethod
    def _capture_amount_text(cls, data: Any) -> Any:
        if isinstance(data, dict) and 'amount_text' not in data:
            raw_amount = data.get('amount')
            if isinstance(raw_amount, (str, int, float, Decimal)):
                data = {**data, 'amount_text': str(raw_amount)}
        return data

    @model_validator(mode='after')
    def _check_amount_text(self) -> LedgerEntry:
        if self.amount <= 0:
            raise PydanticCustomError('money_amount', 'Entry amount must be strictly positive.')
        try:
            text_amount = Decimal(self.amount_text)
        except InvalidOperation as exc:
            raise PydanticCustomError(
                'money_amount',
                'amount_text is not a valid decimal number.',
            ) from exc
        if text_amount != self.amount:
            raise PydanticCustomError(
                'money_amount',
                'amount_text must spell the same amount as amount.',
            )
        return self


class CashEntry(LedgerEntry):
    """Entry through the cash gate.

    Metal, bond and testing codes such as ``XAU`` or ``XTS`` are rejected here
    by :class:`~pydantic_extra_types.currency_code.Currency`; such documents
    must arrive as :class:`VoucherEntry` instead.
    """

    instrument: Currency


class VoucherEntry(LedgerEntry):
    """Entry through the partner credential gate.

    Accepts the full :class:`~pydantic_extra_types.currency_code.ISO4217` set,
    including precious-metal and testing codes. Voucher entries never enter the
    cash warehouse, even when they share a business number with a cash entry.
    """

    instrument: ISO4217


class Disposition(str, Enum):
    """The three handover conclusions."""

    READY = 'ready'
    CORRECT_SOURCE = 'correct_source'
    HOLD_NO_RULE = 'hold_no_rule'


class Warehouse(str, Enum):
    """Which warehouse an entry is destined for."""

    CASH = 'cash'
    VOUCHER = 'voucher'


class ReconciliationResult(BaseModel):
    """The conclusion for one entry, keyed by purpose and rule version."""

    model_config = ConfigDict(frozen=True)

    entry_id: str
    business_no: str
    instrument: str
    amount: Decimal
    amount_text: str
    disposition: Disposition
    warehouse: Warehouse
    rule_version: str
    pricing_rule: str
    referenced_entry_id: str | None
    detail: str


class GroupSummary(BaseModel):
    """Totals for one ``(business number, instrument, warehouse)`` group.

    Entries sharing a business number are never merged across instruments or
    warehouses, so a cash USD bill and a voucher XAU bill stay in separate
    groups even when they carry the same business number.
    """

    model_config = ConfigDict(frozen=True)

    business_no: str
    instrument: str
    warehouse: Warehouse
    entry_count: int
    total: Decimal
    amount_texts: tuple[str, ...]


class ReconciliationReport(BaseModel):
    """Per-entry conclusions and the admitted-entry summaries."""

    results: tuple[ReconciliationResult, ...]
    summaries: tuple[GroupSummary, ...]


class Reconciler:
    """Reconcile a batch of entries against a caller-supplied rulebook."""

    def __init__(self, rulebook: Rulebook) -> None:
        self._rulebook = rulebook

    def reconcile(self, entries: Iterable[LedgerEntry]) -> ReconciliationReport:
        """Reconcile ``entries`` and return per-entry conclusions plus summaries."""
        batch = list(entries)
        by_id = {entry.entry_id: entry for entry in batch}
        results = tuple(self._reconcile_one(entry, by_id) for entry in batch)
        summaries = tuple(self._summarize(batch, results))
        return ReconciliationReport(results=results, summaries=summaries)

    def _reconcile_one(
        self, entry: LedgerEntry, by_id: dict[str, LedgerEntry]
    ) -> ReconciliationResult:
        reference = entry.reversal_of
        if reference is not None:
            disposition, detail = self._check_reversal(entry, reference, by_id)
        else:
            disposition, detail = self._check_original(entry)
        return ReconciliationResult(
            entry_id=entry.entry_id,
            business_no=entry.business_no,
            instrument=entry.instrument,
            amount=entry.amount,
            amount_text=entry.amount_text,
            disposition=disposition,
            warehouse=self._warehouse(entry),
            rule_version=entry.rule_version,
            pricing_rule=entry.pricing_rule,
            referenced_entry_id=entry.reversal_of,
            detail=detail,
        )

    def _check_original(self, entry: LedgerEntry) -> tuple[Disposition, str]:
        rule = self._rulebook.rule_for(entry.instrument, entry.rule_version)
        if rule is None:
            return (
                Disposition.HOLD_NO_RULE,
                f'No pricing rule supplied for {entry.instrument}@{entry.rule_version}.',
            )
        if rule.rule_id != entry.pricing_rule:
            return (
                Disposition.CORRECT_SOURCE,
                f"Declared pricing rule '{entry.pricing_rule}' does not match rulebook rule "
                f"'{rule.rule_id}' for {entry.instrument}@{entry.rule_version}.",
            )
        if not is_amount_aligned(entry.amount, rule.min_unit):
            return (
                Disposition.CORRECT_SOURCE,
                f'Amount {entry.amount_text} is not a whole multiple of the minimum unit '
                f'{rule.min_unit} under {entry.instrument}@{entry.rule_version}.',
            )
        return Disposition.READY, f'Admitted to the {self._warehouse(entry).value} warehouse.'

    def _check_reversal(
        self, entry: LedgerEntry, reference: str, by_id: dict[str, LedgerEntry]
    ) -> tuple[Disposition, str]:
        original = by_id.get(reference)
        if original is None:
            return (
                Disposition.HOLD_NO_RULE,
                f'Referenced original bill {reference!r} is absent from the supplied accounts.',
            )
        if original.instrument != entry.instrument:
            return (
                Disposition.CORRECT_SOURCE,
                'Reversal instrument does not match the referenced original bill.',
            )
        if original.rule_version != entry.rule_version or original.pricing_rule != entry.pricing_rule:
            return (
                Disposition.CORRECT_SOURCE,
                'Reversal must declare the rule version and pricing rule of the referenced original bill.',
            )
        rule = self._rulebook.rule_for(original.instrument, original.rule_version)
        if rule is None:
            return (
                Disposition.HOLD_NO_RULE,
                f'No pricing rule supplied for {original.instrument}@{original.rule_version}.',
            )
        if rule.rule_id != original.pricing_rule:
            return (
                Disposition.CORRECT_SOURCE,
                "The referenced original bill declares a pricing rule absent from the rulebook.",
            )
        if entry.amount != original.amount:
            return (
                Disposition.CORRECT_SOURCE,
                'Reversal amount must equal the amount of the referenced original bill.',
            )
        if not is_amount_aligned(entry.amount, rule.min_unit):
            return (
                Disposition.CORRECT_SOURCE,
                'Reversal amount is not aligned with the minimum unit of the original bill version.',
            )
        return (
            Disposition.READY,
            f'Checked under {entry.instrument}@{entry.rule_version} of the referenced original bill.',
        )

    def _summarize(
        self, batch: list[LedgerEntry], results: tuple[ReconciliationResult, ...]
    ) -> list[GroupSummary]:
        result_by_id = {result.entry_id: result for result in results}
        groups: dict[tuple[str, str, Warehouse], list[LedgerEntry]] = {}
        for entry in batch:
            result = result_by_id[entry.entry_id]
            if result.disposition is not Disposition.READY:
                continue
            key = (entry.business_no, entry.instrument, result.warehouse)
            groups.setdefault(key, []).append(entry)
        summaries: list[GroupSummary] = []
        for (business_no, instrument, warehouse), group in sorted(groups.items()):
            summaries.append(
                GroupSummary(
                    business_no=business_no,
                    instrument=instrument,
                    warehouse=warehouse,
                    entry_count=len(group),
                    total=sum((item.amount for item in group), Decimal('0')),
                    amount_texts=tuple(item.amount_text for item in group),
                )
            )
        return summaries

    @staticmethod
    def _warehouse(entry: LedgerEntry) -> Warehouse:
        if isinstance(entry, VoucherEntry):
            return Warehouse.VOUCHER
        return Warehouse.CASH
