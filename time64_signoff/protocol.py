"""Segmented preview delivery, signed receipts, withdrawal and recovery.

The source cursor is forward-only and each source segment is read exactly once.
Every confirmed row issuance produces a hash-chained receipt carrying the
original version, block, physical row, true tick and the exact signing rule.
Receipts are appended to a JSONL log so a disconnected receiver can recover by
re-verifying the log against the immutable tick ledger and the license ledger
without re-reading the source.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from time64_signoff.core import (
    FORMAT_DB_STRING,
    FORMAT_NULL,
    MACHINE_CLOCK,
    MACHINE_DURATION,
    MACHINES,
    RULE_NATIVE_EXACT,
    RULE_TRUE_NULL,
    LedgerRow,
    License,
    LicenseLedger,
    RowCoord,
    Time64Codec,
    audit_rows,
    canonical_jsonable,
)
from time64_signoff.fixtures import (
    BATCH_ID,
    BLOCK_SEG1,
    BLOCK_SEG2,
    SOURCE_VERSION,
    batch_segments,
)

RECEIPT_GENESIS_HASH = "GENESIS"


def receipt_hash(receipt_fields: dict[str, Any]) -> str:
    payload = {key: value for key, value in receipt_fields.items() if key != "receipt_hash"}
    return hashlib.sha256(canonical_jsonable(payload).encode("utf-8")).hexdigest()


@dataclass
class Receipt:
    receipt_id: str
    seq: int
    prev_hash: str
    receipt_hash: str
    batch_id: str
    segment_seq: int
    source_version: str
    block_id: str
    physical_row: int
    case_id: str | None
    tick: int | None
    machine: str
    issued_format: str
    value_repr: str | None
    roundtrip_ticks: int | None
    exact: bool
    rule_id: str
    rule_kind: str
    replaces_receipt_id: str | None = None
    withdrawal_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class ReceiptStore:
    """Append-only hash-chained receipt log with JSONL durability."""

    def __init__(self, receipts: list[Receipt] | None = None) -> None:
        self._receipts: list[Receipt] = list(receipts or [])

    @property
    def receipts(self) -> list[Receipt]:
        return list(self._receipts)

    def __len__(self) -> int:
        return len(self._receipts)

    def add(
        self,
        *,
        batch_id: str,
        segment_seq: int,
        row: LedgerRow,
        machine: str,
        issued_format: str,
        value_repr: str | None,
        roundtrip_ticks: int | None,
        exact: bool,
        rule_id: str,
        rule_kind: str,
        replaces_receipt_id: str | None = None,
        withdrawal_id: str | None = None,
    ) -> Receipt:
        seq = len(self._receipts) + 1
        prev_hash = self._receipts[-1].receipt_hash if self._receipts else RECEIPT_GENESIS_HASH
        receipt = Receipt(
            receipt_id=f"RCP-{seq:05d}",
            seq=seq,
            prev_hash=prev_hash,
            receipt_hash="",
            batch_id=batch_id,
            segment_seq=segment_seq,
            source_version=row.version,
            block_id=row.block_id,
            physical_row=row.phys_row,
            case_id=row.case_id,
            tick=row.tick,
            machine=machine,
            issued_format=issued_format,
            value_repr=value_repr,
            roundtrip_ticks=roundtrip_ticks,
            exact=exact,
            rule_id=rule_id,
            rule_kind=rule_kind,
            replaces_receipt_id=replaces_receipt_id,
            withdrawal_id=withdrawal_id,
        )
        receipt.receipt_hash = receipt_hash(receipt.to_dict())
        self._receipts.append(receipt)
        return receipt

    def flush(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            for receipt in self._receipts:
                handle.write(json.dumps(receipt.to_dict(), ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, path: str | Path) -> ReceiptStore:
        receipts: list[Receipt] = []
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    receipts.append(Receipt(**json.loads(line)))
        return cls(receipts)

    def verify_chain(self) -> list[str]:
        errors: list[str] = []
        previous = RECEIPT_GENESIS_HASH
        for receipt in self._receipts:
            expected = receipt_hash(receipt.to_dict())
            if expected != receipt.receipt_hash:
                errors.append(f"receipt {receipt.receipt_id} hash mismatch")
            if receipt.prev_hash != previous:
                errors.append(f"receipt {receipt.receipt_id} chain link broken")
            previous = receipt.receipt_hash
        return errors


@dataclass
class Withdrawal:
    withdrawal_id: str
    seq: int
    batch_id: str
    segment_seq: int
    receipt_ids: list[str]
    reason_code: str
    reason_zh: str
    superseded_plan_id: str
    new_plan_id: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class WithdrawalLog:
    def __init__(self, withdrawals: list[Withdrawal] | None = None) -> None:
        self._withdrawals: list[Withdrawal] = list(withdrawals or [])

    @property
    def withdrawals(self) -> list[Withdrawal]:
        return list(self._withdrawals)

    def add(
        self,
        *,
        withdrawal_id: str,
        batch_id: str,
        segment_seq: int,
        receipt_ids: list[str],
        reason_code: str,
        reason_zh: str,
        superseded_plan_id: str,
        new_plan_id: str,
    ) -> Withdrawal:
        withdrawal = Withdrawal(
            withdrawal_id=withdrawal_id,
            seq=len(self._withdrawals) + 1,
            batch_id=batch_id,
            segment_seq=segment_seq,
            receipt_ids=list(receipt_ids),
            reason_code=reason_code,
            reason_zh=reason_zh,
            superseded_plan_id=superseded_plan_id,
            new_plan_id=new_plan_id,
        )
        self._withdrawals.append(withdrawal)
        return withdrawal

    def flush(self, path: str | Path) -> None:
        path = Path(path)
        with open(path, "w", encoding="utf-8") as handle:
            for withdrawal in self._withdrawals:
                handle.write(json.dumps(withdrawal.to_dict(), ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, path: str | Path) -> WithdrawalLog:
        withdrawals: list[Withdrawal] = []
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    withdrawals.append(Withdrawal(**json.loads(line)))
        return cls(withdrawals)

    def withdrawn_receipt_ids(self) -> set[str]:
        return {receipt_id for withdrawal in self._withdrawals for receipt_id in withdrawal.receipt_ids}


class SourceExhaustedError(RuntimeError):
    pass


class ForwardOnlySource:
    """Single-pass forward cursor over preview segments.  No seek or re-read."""

    def __init__(self, segments: list[Any], version: str = SOURCE_VERSION) -> None:
        self._segments = list(segments)
        self.version = version
        self._cursor = 0
        self.rows_read = 0
        self.segments_read: list[str] = []

    def read_next(self) -> tuple[Any, list[LedgerRow]]:
        if self._cursor >= len(self._segments):
            raise SourceExhaustedError("forward-only source has no unread segment")
        segment_spec = self._segments[self._cursor]
        self._cursor += 1
        rows = [
            LedgerRow(
                version=self.version,
                block_id=segment_spec.block_id,
                phys_row=index,
                case_id=case_id,
                tick=tick,
            )
            for index, (case_id, tick) in enumerate(segment_spec.matrix)
        ]
        self.rows_read += len(rows)
        self.segments_read.append(segment_spec.block_id)
        return segment_spec, rows

    def remaining_segments(self) -> int:
        return len(self._segments) - self._cursor


@dataclass
class SegmentAck:
    batch_id: str
    segment_seq: int
    block_id: str
    rows_in_segment: int
    source_rows_read_total: int
    confirmed_by_machine: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pending_by_machine: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    continuation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def seed_main_column_licenses(version: str = SOURCE_VERSION) -> LicenseLedger:
    """The exact original grant state of the mandated six-row small column."""
    ledger = LicenseLedger()
    ledger.grant(
        license_id="LIC-59928-CLK-BLK1-R2-STRING",
        version=version,
        block_id="blk-59928-1",
        phys_row=2,
        machine=MACHINE_CLOCK,
        note="小列原许可：钟点机对 1500 格允许回退九位小数字符串",
    )
    ledger.grant(
        license_id="LIC-59928-CLK-BLK1-R4-STRING",
        version=version,
        block_id="blk-59928-1",
        phys_row=4,
        machine=MACHINE_CLOCK,
        note="小列原许可：钟点机对 86400000000001 超一日格允许回退字符串",
    )
    ledger.grant(
        license_id="LIC-59928-DUR-BLK1-R3-STRING",
        version=version,
        block_id="blk-59928-1",
        phys_row=3,
        machine=MACHINE_DURATION,
        note="小列原许可：时长机对 -1500 负值格允许回退字符串",
    )
    return ledger


def seed_batch_preview_licenses(version: str = SOURCE_VERSION) -> LicenseLedger:
    """The same policy shape on the batch preview fragments."""
    ledger = LicenseLedger()
    ledger.grant(
        license_id="LIC-59928-CLK-SEG2-R0-STRING",
        version=version,
        block_id=BLOCK_SEG2,
        phys_row=0,
        machine=MACHINE_CLOCK,
        batch_id=BATCH_ID,
        note="原状态：只给钟点机授权第二区段 1500 字符串",
    )
    ledger.grant(
        license_id="LIC-59928-CLK-SEG2-R2-STRING",
        version=version,
        block_id=BLOCK_SEG2,
        phys_row=2,
        machine=MACHINE_CLOCK,
        batch_id=BATCH_ID,
        note="原状态：钟点机对超一日格的字符串授权",
    )
    ledger.grant(
        license_id="LIC-59928-DUR-SEG2-R1-STRING",
        version=version,
        block_id=BLOCK_SEG2,
        phys_row=1,
        machine=MACHINE_DURATION,
        batch_id=BATCH_ID,
        note="原状态：只给时长机授权负值 -1500 字符串",
    )
    return ledger


def run_preview_segment(
    *,
    batch_id: str,
    segment_seq: int,
    block_id: str,
    rows: list[LedgerRow],
    licenses: LicenseLedger,
    codec: Time64Codec,
    store: ReceiptStore,
    source_rows_read_total: int,
) -> SegmentAck:
    view = audit_rows(rows, licenses, codec)
    confirmed: dict[str, list[dict[str, Any]]] = {machine: [] for machine in MACHINES}
    pending: dict[str, list[dict[str, Any]]] = {machine: [] for machine in MACHINES}
    for record in view.rows:
        for machine in MACHINES:
            verdict = record.verdict_for(machine)
            if verdict.decision in ("released_object", "released_string", "null_passthrough"):
                reading = verdict.object_reading
                if verdict.issued_format == FORMAT_NULL:
                    receipt_value_repr: str | None = None
                    receipt_roundtrip: int | None = None
                    receipt_exact = True
                elif verdict.issued_format == FORMAT_DB_STRING and record.string_reading:
                    receipt_value_repr = record.string_reading.text
                    receipt_roundtrip = record.string_reading.roundtrip_ticks
                    receipt_exact = True
                else:
                    receipt_value_repr = reading.value_repr
                    receipt_roundtrip = reading.writeback_ticks
                    receipt_exact = reading.exact
                receipt = store.add(
                    batch_id=batch_id,
                    segment_seq=segment_seq,
                    row=record.row,
                    machine=machine,
                    issued_format=verdict.issued_format or FORMAT_NULL,
                    value_repr=receipt_value_repr,
                    roundtrip_ticks=receipt_roundtrip,
                    exact=receipt_exact,
                    rule_id=verdict.rule_id or RULE_NATIVE_EXACT,
                    rule_kind=verdict.rule_kind or "native_object_scale9_exact",
                )
                confirmed[machine].append(receipt.to_dict())
            elif verdict.decision == "pending_verification":
                pending[machine].append(
                    {
                        "block_id": record.coord.block_id,
                        "physical_row": record.coord.phys_row,
                        "case_id": record.row.case_id,
                        "tick": record.row.tick,
                        "reason_code": verdict.reason_code,
                        "reason_zh": verdict.reason_zh,
                    }
                )
    last_row = rows[-1]
    ack = SegmentAck(
        batch_id=batch_id,
        segment_seq=segment_seq,
        block_id=block_id,
        rows_in_segment=len(rows),
        source_rows_read_total=source_rows_read_total,
        confirmed_by_machine=confirmed,
        pending_by_machine=pending,
        continuation={
            "batch_id": batch_id,
            "segment_seq": segment_seq,
            "cursor_block_id": last_row.block_id,
            "cursor_physical_row": last_row.phys_row,
            "next_read_hint": "advance forward to the next unread segment; source is never reread",
            "receipts_total": len(store),
        },
    )
    return ack


@dataclass
class PlanItem:
    source_version: str
    block_id: str
    physical_row: int
    case_id: str | None
    tick: int | None
    machine: str
    issued_format: str
    value_text: str | None
    license_id: str | None
    rule_id: str

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class UniformStringPlan:
    plan_id: str
    batch_id: str
    target_format: str
    feasible: bool
    items: list[PlanItem]
    missing_grants: list[dict[str, Any]]
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "batch_id": self.batch_id,
            "required_column_signing_type": self.target_format,
            "unification_rule": "one column for the batch uses one signing type; per-row string substitution is "
            "allowed only with an exact (version, block, physical row, machine) db_string license",
            "feasible": self.feasible,
            "item_count": len(self.items),
            "missing_grants": self.missing_grants,
            "notes": self.notes,
            "items": [item.to_dict() for item in self.items],
        }


def build_uniform_string_plan(
    batch_id: str,
    batch_rows: list[LedgerRow],
    licenses: LicenseLedger,
    codec: Time64Codec,
    plan_suffix: str = "initial",
) -> UniformStringPlan:
    items: list[PlanItem] = []
    missing: list[dict[str, Any]] = []
    for row in batch_rows:
        for machine in MACHINES:
            coord = row.coord
            if row.is_null:
                items.append(
                    PlanItem(
                        source_version=row.version,
                        block_id=row.block_id,
                        physical_row=row.phys_row,
                        case_id=row.case_id,
                        tick=None,
                        machine=machine,
                        issued_format=FORMAT_NULL,
                        value_text=None,
                        license_id=None,
                        rule_id=RULE_TRUE_NULL,
                    )
                )
                continue
            text = codec.ticks_to_string(row.tick)  # type: ignore[arg-type]
            roundtrip = codec.string_to_ticks(text)
            exact = roundtrip == row.tick
            license_item = licenses.allows(coord, machine, FORMAT_DB_STRING)
            if exact and license_item is not None:
                items.append(
                    PlanItem(
                        source_version=row.version,
                        block_id=row.block_id,
                        physical_row=row.phys_row,
                        case_id=row.case_id,
                        tick=row.tick,
                        machine=machine,
                        issued_format=FORMAT_DB_STRING,
                        value_text=text,
                        license_id=license_item.license_id,
                        rule_id=license_item.license_id,
                    )
                )
            else:
                missing.append(
                    {
                        "source_version": row.version,
                        "block_id": row.block_id,
                        "physical_row": row.phys_row,
                        "case_id": row.case_id,
                        "tick": row.tick,
                        "machine": machine,
                        "missing_format": FORMAT_DB_STRING,
                        "string_exact": exact,
                    }
                )
    notes = [
        "native datetime.time and datetime.timedelta objects are microsecond limited and cannot unify the "
        "special rows across both receivers at scale 9",
        "the uniform batch signing type is the database canonical string with exactly nine fractional digits",
        "true null rows are carried as null alongside the string column and need no string license",
    ]
    return UniformStringPlan(
        plan_id=f"PLAN-{batch_id}-uniform-string-{plan_suffix}",
        batch_id=batch_id,
        target_format=FORMAT_DB_STRING,
        feasible=not missing,
        items=items,
        missing_grants=missing,
        notes=notes,
    )


def supplement_batch_string_licenses(
    licenses: LicenseLedger,
    batch_id: str,
    batch_rows: list[LedgerRow],
) -> list[License]:
    """Materialize one exact per-row string grant for every committed row and machine.

    This is the explicit "补齐两台的字符串签发许可" operation.  It never writes
    a wildcard: each grant still names the original version, block and physical
    row.  Grants that already exist for the exact key are returned unchanged.
    """
    ensured: list[License] = []
    for row in batch_rows:
        if row.is_null:
            continue
        for machine in MACHINES:
            short_machine = "CLK" if machine == MACHINE_CLOCK else "DUR"
            license_id = f"LIC-SUP-{batch_id}-{short_machine}-{row.block_id}-R{row.phys_row}-STRING"
            license_item = licenses.grant(
                license_id=license_id,
                version=row.version,
                block_id=row.block_id,
                phys_row=row.phys_row,
                machine=machine,
                signing_format=FORMAT_DB_STRING,
                batch_id=batch_id,
                grant_kind="batch_supplement",
                note="批次统一字符串签发补齐许可：仅作用于本原版/本块/本行/本机",
            )
            ensured.append(license_item)
    return ensured


@dataclass
class RecoveryReport:
    ok: bool
    checks: list[dict[str, Any]]
    errors: list[str]
    receipt_count: int
    withdrawn_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "receipt_count": self.receipt_count,
            "withdrawn_count": self.withdrawn_count,
            "checks": self.checks,
            "errors": self.errors,
        }


def recover_and_verify(
    *,
    store: ReceiptStore,
    withdrawal_log: WithdrawalLog | None,
    ledger_rows: list[LedgerRow],
    licenses: LicenseLedger,
    codec: Time64Codec,
) -> RecoveryReport:
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    chain_errors = store.verify_chain()
    errors.extend(chain_errors)
    checks.append({"check": "hash_chain", "ok": not chain_errors, "detail": f"{len(store)} receipts chained"})

    ledger_index: dict[tuple[str, str, int], LedgerRow] = {(row.version, row.block_id, row.phys_row): row for row in ledger_rows}
    withdrawn_ids = withdrawal_log.withdrawn_receipt_ids() if withdrawal_log else set()

    for receipt in store.receipts:
        label = f"{receipt.receipt_id} {receipt.machine} {receipt.block_id}#r{receipt.physical_row}"
        row = ledger_index.get((receipt.source_version, receipt.block_id, receipt.physical_row))
        if row is None:
            errors.append(f"{label}: coordinate not present in immutable tick ledger")
            checks.append({"check": "ledger_coordinate", "receipt": receipt.receipt_id, "ok": False})
            continue
        tick_ok = receipt.tick == row.tick
        if not tick_ok:
            errors.append(f"{label}: receipt tick {receipt.tick} != ledger tick {row.tick}")
        checks.append(
            {
                "check": "ledger_coordinate_and_tick",
                "receipt": receipt.receipt_id,
                "ok": tick_ok,
                "block_id": receipt.block_id,
                "physical_row": receipt.physical_row,
                "tick": receipt.tick,
            }
        )

        rule_ok = True
        rule_detail = ""
        if receipt.rule_kind == "true_null_bitmap":
            rule_ok = row.is_null and receipt.issued_format == FORMAT_NULL
            rule_detail = "null bitmap rule"
        elif receipt.rule_kind == "native_object_scale9_exact":
            if row.tick is None:
                rule_ok = False
            else:
                if receipt.machine == MACHINE_CLOCK:
                    obj = codec.ticks_to_clock_time(row.tick)
                    writeback = codec.clock_time_to_ticks(obj)
                else:
                    obj = codec.ticks_to_timedelta(row.tick)
                    writeback = codec.timedelta_to_ticks(obj)
                rule_ok = repr(obj) == receipt.value_repr and writeback == row.tick and receipt.exact
            rule_detail = "native object write-back equals original tick"
        elif receipt.rule_kind in ("cell_license_db_string", "batch_supplement_db_string"):
            license_item = licenses.allows(
                RowCoord(receipt.source_version, receipt.block_id, receipt.physical_row), receipt.machine, FORMAT_DB_STRING
            )
            if license_item is None or license_item.license_id != receipt.rule_id:
                rule_ok = False
                rule_detail = "license missing or rule id mismatch"
            elif row.tick is None or receipt.value_repr is None:
                rule_ok = False
                rule_detail = "string receipt on null row"
            else:
                reparsed = codec.string_to_ticks(receipt.value_repr)
                rule_ok = (
                    license_item.applies_to(
                        RowCoord(receipt.source_version, receipt.block_id, receipt.physical_row),
                        receipt.machine,
                        FORMAT_DB_STRING,
                    )
                    and reparsed == row.tick
                    and receipt.roundtrip_ticks == row.tick
                    and receipt.exact
                )
                rule_detail = f"license {receipt.rule_id} scoped to exact coordinate; string reparses to {reparsed}"
        else:
            rule_ok = False
            rule_detail = f"unknown rule kind {receipt.rule_kind}"
        if not rule_ok:
            errors.append(f"{label}: rule verification failed ({rule_detail})")
        checks.append(
            {
                "check": "signing_rule",
                "receipt": receipt.receipt_id,
                "ok": rule_ok,
                "rule_id": receipt.rule_id,
                "rule_kind": receipt.rule_kind,
                "detail": rule_detail,
                "withdrawn": receipt.receipt_id in withdrawn_ids,
            }
        )

    for withdrawal in withdrawal_log.withdrawals if withdrawal_log else ():
        missing = [rid for rid in withdrawal.receipt_ids if not any(r.receipt_id == rid for r in store.receipts)]
        ok = not missing
        if not ok:
            errors.append(f"withdrawal {withdrawal.withdrawal_id} references missing receipts {missing}")
        checks.append(
            {
                "check": "withdrawal_references",
                "withdrawal_id": withdrawal.withdrawal_id,
                "ok": ok,
                "receipt_ids": withdrawal.receipt_ids,
            }
        )

    return RecoveryReport(
        ok=not errors,
        checks=checks,
        errors=errors,
        receipt_count=len(store),
        withdrawn_count=len(withdrawn_ids),
    )


def reconcile_active_plan(store: ReceiptStore, withdrawal_log: WithdrawalLog, plan: UniformStringPlan) -> dict[str, Any]:
    withdrawn = withdrawal_log.withdrawn_receipt_ids()
    active = [receipt for receipt in store.receipts if receipt.receipt_id not in withdrawn]
    expected: dict[tuple[str, str, int, str], PlanItem] = {
        (item.source_version, item.block_id, item.physical_row, item.machine): item for item in plan.items
    }
    problems: list[str] = []
    seen: set[tuple[str, str, int, str]] = set()
    for receipt in active:
        key = (receipt.source_version, receipt.block_id, receipt.physical_row, receipt.machine)
        if key in seen:
            problems.append(f"duplicate active issuance for {key}: {receipt.receipt_id}")
        seen.add(key)
        item = expected.get(key)
        if item is None:
            problems.append(f"active receipt {receipt.receipt_id} has no plan item for {key}")
            continue
        if receipt.issued_format != item.issued_format:
            problems.append(f"{key}: receipt format {receipt.issued_format} != plan {item.issued_format}")
        if item.issued_format == FORMAT_DB_STRING and receipt.value_repr != item.value_text:
            problems.append(f"{key}: receipt string differs from plan text")
        if item.license_id is not None and receipt.rule_id != item.license_id:
            problems.append(f"{key}: receipt rule {receipt.rule_id} != plan license {item.license_id}")
    for key in expected:
        if key not in seen:
            problems.append(f"plan item {key} has no active receipt")
    return {
        "ok": not problems,
        "active_receipt_count": len(active),
        "plan_item_count": len(plan.items),
        "covered_coordinates": len(seen),
        "problems": problems,
    }


def write_jsonl(path: str | Path, rows: list[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_batch_scenario(output_dir: str | Path, codec: Time64Codec) -> dict[str, Any]:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    version = SOURCE_VERSION
    segment_specs = batch_segments()
    all_batch_rows: list[LedgerRow] = []
    for spec in segment_specs:
        all_batch_rows.extend(
            LedgerRow(version=version, block_id=spec.block_id, phys_row=index, case_id=case_id, tick=tick)
            for index, (case_id, tick) in enumerate(spec.matrix)
        )

    # ---- Branch A: incremental preview, blocked unification, supplement, withdraw, reissue ----
    source = ForwardOnlySource(segment_specs, version=version)
    licenses = seed_batch_preview_licenses(version)
    store = ReceiptStore()

    spec1, rows1 = source.read_next()
    ack1 = run_preview_segment(
        batch_id=BATCH_ID,
        segment_seq=spec1.seq,
        block_id=spec1.block_id,
        rows=rows1,
        licenses=licenses,
        codec=codec,
        store=store,
        source_rows_read_total=source.rows_read,
    )
    store.flush(output / "receipts.jsonl")

    recovery_checkpoint_1 = recover_and_verify(
        store=ReceiptStore.load(output / "receipts.jsonl"),
        withdrawal_log=None,
        ledger_rows=rows1,
        licenses=licenses,
        codec=codec,
    )

    # Simulate disconnect/reconnect: reload the durable log into a fresh store before segment two.
    store = ReceiptStore.load(output / "receipts.jsonl")
    spec2, rows2 = source.read_next()
    ack2 = run_preview_segment(
        batch_id=BATCH_ID,
        segment_seq=spec2.seq,
        block_id=spec2.block_id,
        rows=rows2,
        licenses=licenses,
        codec=codec,
        store=store,
        source_rows_read_total=source.rows_read,
    )
    store.flush(output / "receipts.jsonl")

    plan_initial = build_uniform_string_plan(BATCH_ID, all_batch_rows, licenses, codec, plan_suffix="before-supplement")

    # The operator chooses the allowed path: supplement both machines' string licenses for every
    # committed row, then switch the whole batch column to one uniform string signing type.
    ensured = supplement_batch_string_licenses(licenses, BATCH_ID, all_batch_rows)
    plan_uniform = build_uniform_string_plan(BATCH_ID, all_batch_rows, licenses, codec, plan_suffix="after-supplement")

    withdrawal_log = WithdrawalLog()
    seg1_receipt_ids = [receipt.receipt_id for receipt in store.receipts if receipt.segment_seq == 1]
    withdrawal = withdrawal_log.add(
        withdrawal_id="WDR-BATCH-GSB59928-0001",
        batch_id=BATCH_ID,
        segment_seq=1,
        receipt_ids=seg1_receipt_ids,
        reason_code="WITHDRAW_OBJECT_PREVIEW_FOR_UNIFORM_STRING_COLUMN",
        reason_zh="整批统一改用九位小数字符串签发类型；第一区段原以各机 Python 对象出件，"
        "格式与新整批栏 incompatible，必须清楚撤回原出件后按字符串重新签发，禁止混发两份不兼容列。",
        superseded_plan_id=plan_initial.plan_id,
        new_plan_id=plan_uniform.plan_id,
    )

    # Re-issue segment one as uniform string receipts linked to the withdrawal.
    seg1_by_coord: dict[tuple[str, int], LedgerRow] = {(row.block_id, row.phys_row): row for row in rows1}
    old_seg1 = [receipt for receipt in store.receipts if receipt.segment_seq == 1]
    old_id_by_machine_coord = {(receipt.block_id, receipt.physical_row, receipt.machine): receipt.receipt_id for receipt in old_seg1}
    for item in plan_uniform.items:
        if item.block_id != BLOCK_SEG1 or item.issued_format != FORMAT_DB_STRING:
            continue
        row = seg1_by_coord[(item.block_id, item.physical_row)]
        old_id = old_id_by_machine_coord[(item.block_id, item.physical_row, item.machine)]
        store.add(
            batch_id=BATCH_ID,
            segment_seq=1,
            row=row,
            machine=item.machine,
            issued_format=FORMAT_DB_STRING,
            value_repr=item.value_text,
            roundtrip_ticks=row.tick,
            exact=True,
            rule_id=item.license_id or "",
            rule_kind="batch_supplement_db_string",
            replaces_receipt_id=old_id,
            withdrawal_id=withdrawal.withdrawal_id,
        )

    # Issue the segment-two cells that were pending under the original partial grants.
    seg2_by_coord = {(row.block_id, row.phys_row): row for row in rows2}
    active_keys_before = {
        (receipt.block_id, receipt.physical_row, receipt.machine) for receipt in store.receipts if receipt.withdrawal_id is None
    }
    for item in plan_uniform.items:
        if item.block_id != BLOCK_SEG2 or item.issued_format != FORMAT_DB_STRING:
            continue
        key = (item.block_id, item.physical_row, item.machine)
        if key in active_keys_before:
            continue
        row = seg2_by_coord[(item.block_id, item.physical_row)]
        store.add(
            batch_id=BATCH_ID,
            segment_seq=2,
            row=row,
            machine=item.machine,
            issued_format=FORMAT_DB_STRING,
            value_repr=item.value_text,
            roundtrip_ticks=row.tick,
            exact=True,
            rule_id=item.license_id or "",
            rule_kind="batch_supplement_db_string",
        )

    store.flush(output / "receipts.jsonl")
    withdrawal_log.flush(output / "withdrawals.jsonl")

    final_store = ReceiptStore.load(output / "receipts.jsonl")
    final_withdrawals = WithdrawalLog.load(output / "withdrawals.jsonl")
    recovery_checkpoint_2 = recover_and_verify(
        store=final_store,
        withdrawal_log=final_withdrawals,
        ledger_rows=all_batch_rows,
        licenses=licenses,
        codec=codec,
    )
    reconciliation = reconcile_active_plan(final_store, final_withdrawals, plan_uniform)

    acks = [ack1.to_dict(), ack2.to_dict()]
    write_jsonl(output / "segment_acks.jsonl", acks)
    (output / "segment_acks.json").write_text(json.dumps(acks, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "batch_plan_initial.json").write_text(json.dumps(plan_initial.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "batch_plan_uniform_string.json").write_text(
        json.dumps(plan_uniform.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    recovery_report = {
        "checkpoint_after_segment_1": recovery_checkpoint_1.to_dict(),
        "checkpoint_after_uniform_switch": recovery_checkpoint_2.to_dict(),
        "plan_reconciliation": reconciliation,
        "source_forward_once": {
            "segments_read": source.segments_read,
            "rows_read_total": source.rows_read,
            "committed_rows": len(all_batch_rows),
            "each_segment_read_once": source.segments_read == [spec.block_id for spec in segment_specs],
            "no_reread_possible": True,
        },
    }
    (output / "recovery_report.json").write_text(json.dumps(recovery_report, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- Branch B: licenses stay partial -> declare the batch cannot unify, emit no mixed column ----
    blocked = run_blocked_branch(output, codec)

    return {
        "acks": acks,
        "plan_initial": plan_initial.to_dict(),
        "plan_uniform": plan_uniform.to_dict(),
        "supplemented_license_count": len(ensured),
        "withdrawal": withdrawal.to_dict(),
        "recovery_report": recovery_report,
        "blocked_branch": blocked,
        "main_receipt_count": len(final_store),
    }


def run_blocked_branch(output_dir: str | Path, codec: Time64Codec) -> dict[str, Any]:
    output = Path(output_dir)
    version = SOURCE_VERSION
    specs = batch_segments()
    all_rows: list[LedgerRow] = []
    source = ForwardOnlySource(specs, version=version)
    licenses = seed_batch_preview_licenses(version)
    store = ReceiptStore()
    acks = []
    for spec in specs:
        _, rows = source.read_next()
        all_rows.extend(rows)
        ack = run_preview_segment(
            batch_id=BATCH_ID,
            segment_seq=spec.seq,
            block_id=spec.block_id,
            rows=rows,
            licenses=licenses,
            codec=codec,
            store=store,
            source_rows_read_total=source.rows_read,
        )
        acks.append(ack.to_dict())
    store.flush(output / "receipts_blocked_branch.jsonl")
    plan = build_uniform_string_plan(BATCH_ID, all_rows, licenses, codec, plan_suffix="blocked-branch")
    recovery = recover_and_verify(
        store=store,
        withdrawal_log=None,
        ledger_rows=all_rows,
        licenses=licenses,
        codec=codec,
    )
    decision = {
        "decision_id": "DEC-BATCH-GSB59928-UNUNIFIABLE-0001",
        "batch_id": BATCH_ID,
        "policy": "declare_batch_un_unifiable",
        "decision_zh": "原许可状态下两台接收端无法对同一业务批采用同一个签发类型：时长机不能签 1500 与超一日格，"
        "钟点机不能签负值格。按细则判定本批无法统一，不混发两份互不兼容的列；第一区段的对象出件仅作为"
        "已确认预览保留，不升级为整批栏。",
        "uniform_plan_feasible": plan.feasible,
        "missing_grants": plan.missing_grants,
        "segment_acks": acks,
        "receipt_log": "receipts_blocked_branch.jsonl",
        "recovery_ok": recovery.ok,
        "recovery_errors": recovery.errors,
        "source_rows_read_total": source.rows_read,
    }
    (output / "batch_decision_blocked.json").write_text(json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf-8")
    return decision
