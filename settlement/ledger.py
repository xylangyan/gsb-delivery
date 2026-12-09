"""结算账本服务。

职责：

* 接收 Ion 原票（文本/二进制），校验同号同纸、两张小计与成对冲销；
* 客户端提交补单：规划费用最低且每笔过账均被认可的实收明细，WAL 逐笔 fsync；
* 同一 ``request_id`` 的重试返回既有结果，确认回包丢失也不会重复记账；
* 期间可封版、重开；封版期间拒绝新过账；
* 全部状态事件溯源，支持按版本重查旧余额，崩溃后由快照 + WAL 尾部恢复。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional

from .errors import PeriodClosedError, RequestConflictError, VoucherValidationError
from .ionio import (
    annotations_of,
    canonical_fingerprint,
    dump_one,
    ion_list,
    ion_struct,
    is_ion_null,
    load_one,
)
from .model import BackfillRequest, Line, Voucher, parse_voucher
from .planner import Plan, PlanStatus, plan_backfill
from .protocol import parse_request, result_to_ion
from .store import SCHEMA_VERSION, EventStore

Account = tuple[str, str]
ZERO = Decimal("0")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class EntryRecord:
    version: int
    request_id: str
    line: Line
    delta: Decimal
    balance_after: Decimal
    posted_at: str
    fingerprint: str


@dataclass(frozen=True)
class RequestRecord:
    request_id: str
    fingerprint: str
    period: str
    status: PlanStatus
    version: int
    plan: Any
    idempotent: bool = False
    complete: bool = True
    result: Any = None


class LedgerService:
    def __init__(self, directory: str | Path, clock=_now):
        self.store = EventStore(directory)
        self._clock = clock
        self.version = 0
        self.balances: dict[Account, Decimal] = {}
        self.opening_balances: dict[Account, Decimal] = {}
        self.entries: list[EntryRecord] = []
        self.vouchers: dict[str, Voucher] = {}
        self.voucher_payloads: dict[str, Any] = {}
        self.requests: dict[str, RequestRecord] = {}
        self.closed_periods: set[str] = set()
        self._last_seq = -1
        self._recover()

    # ------------------------------------------------------------------ 恢复

    def _recover(self) -> None:
        snapshot = self.store.read_snapshot()
        last_seq = -1
        if snapshot is not None:
            snap, last_seq = snapshot
            self._last_seq = last_seq
            self._load_snapshot(snap)
        self.store.open_wal()
        fallback_seq = last_seq
        for event in self.store.replay():
            if "seq" in event:
                seq = int(event["seq"])
            else:
                # 兼容没有逻辑序号的早期 WAL：按重放次序补号。
                fallback_seq += 1
                seq = fallback_seq
            if seq <= last_seq:
                continue
            self._last_seq = seq
            self._apply(event, replay=True)
        self._rollback_incomplete()

    def _rollback_incomplete(self) -> None:
        """回滚没有终结事件的请求：其 entry_posted 视为未提交事务。"""
        dangling = {
            request_id
            for request_id, record in self.requests.items()
            if not record.complete
        }
        if not dangling:
            return
        removed = [entry for entry in self.entries if entry.request_id in dangling]
        if not removed:
            return
        # 反向冲回，保留期初余额与其他已提交账户。
        for entry in reversed(removed):
            account = (entry.line.store, entry.line.category)
            before = self.balances.get(account, ZERO) - entry.delta
            if account in self.balances or before != 0:
                self.balances[account] = before
        self.entries = [
            entry for entry in self.entries if entry.request_id not in dangling
        ]
        self.version = max((entry.version for entry in self.entries), default=0)

    def _load_snapshot(self, snap: dict) -> None:
        self.version = int(snap["version"])
        self.balances = {
            (str(item["store"]), str(item["category"])): item["amount"]
            for item in snap["balances"]
        }
        opening_field = snap.get("opening")
        if opening_field is not None and not is_ion_null(opening_field):
            self.opening_balances = {
                (str(item["store"]), str(item["category"])): item["amount"]
                for item in opening_field
            }
        else:
            self.opening_balances = {}
        self.closed_periods = {str(p) for p in snap["closed_periods"]}
        self.vouchers = {}
        self.voucher_payloads = {}
        for item in snap["vouchers"]:
            voucher = parse_voucher(item["payload"])
            self.vouchers[voucher.voucher_id] = voucher
            self.voucher_payloads[voucher.voucher_id] = item["payload"]
        self.entries = [self._entry_from_event(item) for item in snap["entries"]]
        self.requests = {
            str(item["request_id"]): RequestRecord(
                request_id=str(item["request_id"]),
                fingerprint=str(item["fingerprint"]),
                period=str(item["period"]),
                status=PlanStatus(str(item["status"])),
                version=int(item["version"]),
                plan=_PlanSentinel,
                complete=bool(item["complete"]) if "complete" in item else True,
                result=self._null_to_none(item.get("result")),
            )
            for item in snap["requests"]
        }

    # ------------------------------------------------------------------ 原票

    def ingest_voucher(self, data: bytes | str | dict) -> Voucher:
        raw = load_one(data) if isinstance(data, (bytes, str)) else data
        voucher = parse_voucher(raw)
        existing = self.vouchers.get(voucher.voucher_id)
        if existing is not None:
            if existing.fingerprint != voucher.fingerprint:
                raise VoucherValidationError(
                    f"同号原票 {voucher.voucher_id} 内容不同，不能当作同一张纸",
                    voucher_id=voucher.voucher_id,
                )
            return existing
        event = ion_struct(("voucher_accepted",), [
            ("voucher_id", voucher.voucher_id),
            ("period", voucher.period),
            ("fingerprint", voucher.fingerprint),
            ("payload", raw),
        ])
        self._append_and_apply(event)
        return voucher

    def get_voucher(self, voucher_id: str) -> Optional[Voucher]:
        return self.vouchers.get(voucher_id)

    def get_voucher_payload(self, voucher_id: str, binary: bool = False) -> bytes:
        raw = self.voucher_payloads[voucher_id]
        return dump_one(raw, binary=binary)

    # ---------------------------------------------------------- 期初审批余量

    def set_opening_balances(self, period: str, balances: dict[Account, Decimal]) -> None:
        if period in self.closed_periods:
            raise PeriodClosedError(f"期间 {period} 已封版")
        rows = ion_list(values=[
            ion_struct(("balance",), [("store", s), ("category", c), ("amount", a)])
            for (s, c), a in sorted(balances.items())
        ])
        event = ion_struct(("opening_balance_set",), [
            ("period", period),
            ("at", self._clock()),
            ("balances", rows),
        ])
        self._append_and_apply(event)

    # ------------------------------------------------------------------ 补单

    def submit_backfill(self, data: bytes | str | dict | BackfillRequest) -> dict:
        request = parse_request(data) if not isinstance(data, BackfillRequest) else data
        existing = self.requests.get(request.request_id)
        if existing is not None:
            if existing.fingerprint != request.fingerprint:
                raise RequestConflictError(
                    f"request_id {request.request_id} 已被不同载荷使用"
                )
            if existing.complete:
                return self._result_for(existing, idempotent_replay=True)
            # 崩溃发生在 registered 与终态事件之间：按既有注册继续完成。
            if request.period in self.closed_periods:
                raise PeriodClosedError(f"期间 {request.period} 已封版，请先重开")
            return self._complete_backfill(request, existing)
        if request.period in self.closed_periods:
            raise PeriodClosedError(f"期间 {request.period} 已封版，请先重开")

        self._assert_new_lines(request)
        registered = ion_struct(("backfill_registered",), [
            ("request_id", request.request_id),
            ("period", request.period),
            ("fingerprint", request.fingerprint),
            ("submitted_at", request.submitted_at or self._clock()),
        ])
        self._append_and_apply(registered)
        pending = self.requests[request.request_id]
        return self._complete_backfill(request, pending)

    def _complete_backfill(
        self, request: BackfillRequest, pending: RequestRecord
    ) -> dict:
        plan = plan_backfill(request, dict(self.balances))
        if plan.status is PlanStatus.OK:
            records, entry_events = self._build_posting(request, plan)
            final_version = self.version + len(records)
            result = result_to_ion(plan, records, final_version, False)
            committed = ion_struct(("backfill_committed",), [
                ("request_id", request.request_id),
                ("status", plan.status.value),
                ("total_fee", plan.total_fee),
                ("version", final_version),
                ("posting_sequence", ion_list(values=plan.posting_sequence)),
                ("chosen_options", ion_list(values=plan.chosen_options)),
                ("result", result),
            ])
            self._commit_group(entry_events + [committed])
            record = RequestRecord(
                request_id=request.request_id,
                fingerprint=request.fingerprint,
                period=request.period,
                status=plan.status,
                version=final_version,
                plan=plan,
                result=result,
            )
            self.requests[request.request_id] = record
            return result

        result = result_to_ion(plan, (), self.version, False)
        rejected = ion_struct(("backfill_rejected",), [
            ("request_id", request.request_id),
            ("status", plan.status.value),
            ("total_fee", plan.total_fee),
            ("detail", plan.detail),
            ("result", result),
            ("violations", ion_list(values=[
                ion_struct(("violation",), [
                    ("store", v.account[0]),
                    ("category", v.account[1]),
                    ("final_balance", v.final_balance),
                    ("shortfall", v.shortfall),
                ]) for v in plan.violations
            ])),
            ("blocks", ion_list(values=[
                ion_struct(("block",), [
                    ("line_id", b.line_id),
                    ("store", b.account[0]),
                    ("category", b.account[1]),
                    ("balance_before", b.balance_before),
                    ("requested_delta", b.requested_delta),
                    ("reason", b.reason),
                ]) for b in plan.blocks
            ])),
        ])
        self._append_and_apply(rejected)
        record = RequestRecord(
            request_id=request.request_id,
            fingerprint=request.fingerprint,
            period=request.period,
            status=plan.status,
            version=self.version,
            plan=plan,
            result=result,
        )
        self.requests[request.request_id] = record
        return result

    def _build_posting(
        self, request: BackfillRequest, plan: Plan
    ) -> tuple[tuple[EntryRecord, ...], list[dict]]:
        all_lines = {line.line_id: line for line in request.required}
        for group in request.option_groups:
            for option in group.options:
                if option.option_id in plan.chosen_options:
                    for line in option.lines:
                        all_lines[line.line_id] = line
        projected = dict(self.balances)
        records: list[EntryRecord] = []
        events: list[dict] = []
        version = self.version
        for line_id in plan.posting_sequence:
            line = all_lines[line_id]
            account = (line.store, line.category)
            before = projected.get(account, ZERO)
            after = before + line.delta
            if after < 0:
                raise RuntimeError("规划器给出的顺序在过账时越界，属于服务内部错误")
            projected[account] = after
            version += 1
            record = EntryRecord(
                version=version,
                request_id=request.request_id,
                line=line,
                delta=line.delta,
                balance_after=after,
                posted_at=self._clock(),
                fingerprint=canonical_fingerprint(line.to_ion()),
            )
            records.append(record)
            events.append(self._entry_event(record))
        return tuple(records), events

    def _commit_group(self, events: list[dict]) -> None:
        """整组事件一次 write/fsync，随后按序应用，保证组提交的原子可见性。"""
        for event in events:
            self._last_seq += 1
            event["seq"] = self._last_seq
        self.store.append_many(events)
        for event in events:
            self._apply(event, replay=False)

    def _assert_new_lines(self, request: BackfillRequest) -> None:
        known = {entry.line.line_id for entry in self.entries}
        candidates = list(request.required)
        for group in request.option_groups:
            for option in group.options:
                candidates.extend(option.lines)
        for line in candidates:
            if line.line_id in known:
                raise RequestConflictError(
                    f"line_id {line.line_id} 已过账；重复更正请使用新的 request 幂等重试"
                )

    def get_request(self, request_id: str) -> Optional[RequestRecord]:
        return self.requests.get(request_id)

    # -------------------------------------------------------------- 期间封版

    def close_period(self, period: str) -> None:
        event = ion_struct(("period_closed",), [("period", period), ("at", self._clock())])
        self._append_and_apply(event)

    def reopen_period(self, period: str) -> None:
        if period not in self.closed_periods:
            return
        event = ion_struct(("period_reopened",), [("period", period), ("at", self._clock())])
        self._append_and_apply(event)

    # ------------------------------------------------------------------ 查询

    def get_balance(self, store: str, category: str) -> Decimal:
        return self.balances.get((store, category), ZERO)

    def get_balances(self) -> dict[Account, Decimal]:
        return dict(self.balances)

    def get_balance_at_version(self, store: str, category: str, version: int) -> Decimal:
        account = (store, category)
        balance = self.opening_balances.get(account, ZERO)
        for entry in self.entries:
            if entry.version > version:
                break
            if entry.line.store == store and entry.line.category == category:
                balance = entry.balance_after
        return balance

    def get_entries(
        self, store: Optional[str] = None, category: Optional[str] = None
    ) -> tuple[EntryRecord, ...]:
        result = self.entries
        if store is not None:
            result = [e for e in result if e.line.store == store]
        if category is not None:
            result = [e for e in result if e.line.category == category]
        return tuple(result)

    def history(self) -> tuple[EntryRecord, ...]:
        return tuple(self.entries)

    # ------------------------------------------------------------------ 快照

    def create_snapshot(self) -> None:
        snapshot = ion_struct(("snapshot",), [
            ("schema_version", SCHEMA_VERSION),
            ("last_seq", self._last_seq),
            ("version", self.version),
            ("closed_periods", ion_list(values=sorted(self.closed_periods))),
            ("balances", ion_list(values=[
                ion_struct(("balance",), [
                    ("store", store), ("category", category), ("amount", amount),
                ])
                for (store, category), amount in sorted(self.balances.items())
            ])),
            ("opening", ion_list(values=[
                ion_struct(("balance",), [
                    ("store", store), ("category", category), ("amount", amount),
                ])
                for (store, category), amount in sorted(self.opening_balances.items())
            ])),
            ("vouchers", ion_list(values=[
                ion_struct(("voucher_ref",), [
                    ("voucher_id", voucher_id),
                    ("payload", self.voucher_payloads[voucher_id]),
                ])
                for voucher_id in sorted(self.vouchers)
            ])),
            ("entries", ion_list(values=[self._entry_event(e) for e in self.entries])),
            ("requests", ion_list(values=[
                ion_struct(("request_ref",), [
                    ("request_id", record.request_id),
                    ("fingerprint", record.fingerprint),
                    ("period", record.period),
                    ("status", record.status.value),
                    ("version", record.version),
                    ("complete", record.complete),
                    ("result", record.result),
                ])
                for record in sorted(self.requests.values(), key=lambda r: r.request_id)
            ])),
        ])
        self.store.write_snapshot(snapshot)
        self.store.discard_wal_prefix(self._last_seq)

    # -------------------------------------------------------------- 内部机制

    def _append_and_apply(self, event: dict) -> None:
        self._last_seq += 1
        event["seq"] = self._last_seq
        self.store.append(event)
        self._apply(event, replay=False)

    def _apply(self, event: dict, replay: bool) -> None:
        ann = annotations_of(event)[0] if annotations_of(event) else ""
        if ann == "voucher_accepted":
            voucher = parse_voucher(event["payload"])
            self.vouchers[voucher.voucher_id] = voucher
            self.voucher_payloads[voucher.voucher_id] = event["payload"]
        elif ann == "opening_balance_set":
            for row in event["balances"]:
                account = (str(row["store"]), str(row["category"]))
                self.balances[account] = row["amount"]
                self.opening_balances[account] = row["amount"]
        elif ann == "entry_posted":
            record = self._entry_from_event(event)
            self.entries.append(record)
            account = (record.line.store, record.line.category)
            self.balances[account] = record.balance_after
            self.version = max(self.version, record.version)
        elif ann == "backfill_registered":
            self.requests.setdefault(str(event["request_id"]), RequestRecord(
                request_id=str(event["request_id"]),
                fingerprint=str(event["fingerprint"]),
                period=str(event["period"]),
                status=PlanStatus.OK,
                version=self.version,
                plan=_PlanSentinel,
                complete=False,
            ))
        elif ann == "backfill_committed":
            request_id = str(event["request_id"])
            self.requests[request_id] = RequestRecord(
                request_id=request_id,
                fingerprint=self.requests[request_id].fingerprint,
                period=self.requests[request_id].period,
                status=PlanStatus(str(event["status"])),
                version=int(event["version"]),
                plan=_PlanSentinel,
                result=event.get("result"),
            )
        elif ann == "backfill_rejected":
            request_id = str(event["request_id"])
            self.requests[request_id] = RequestRecord(
                request_id=request_id,
                fingerprint=self.requests[request_id].fingerprint,
                period=self.requests[request_id].period,
                status=PlanStatus(str(event["status"])),
                version=self.version,
                plan=_PlanSentinel,
                result=event.get("result"),
            )
        elif ann == "period_closed":
            self.closed_periods.add(str(event["period"]))
        elif ann == "period_reopened":
            self.closed_periods.discard(str(event["period"]))
        else:
            raise ValueError(f"未知 WAL 事件类型: {ann}")

    @staticmethod
    def _null_to_none(value: Any) -> Any:
        if value is None or is_ion_null(value):
            return None
        return value

    def _entry_event(self, record: EntryRecord) -> dict:
        return ion_struct(("entry_posted",), [
            ("version", record.version),
            ("request_id", record.request_id),
            ("line", record.line.to_ion()),
            ("delta", record.delta),
            ("balance_after", record.balance_after),
            ("posted_at", record.posted_at),
            ("fingerprint", record.fingerprint),
        ])

    def _entry_from_event(self, event: dict) -> EntryRecord:
        from .model import parse_line

        line_raw = event["line"]
        line = parse_line(line_raw, str(line_raw.get("voucher_id", "")))
        return EntryRecord(
            version=int(event["version"]),
            request_id=str(event["request_id"]),
            line=line,
            delta=event["delta"],
            balance_after=event["balance_after"],
            posted_at=str(event["posted_at"]),
            fingerprint=str(event["fingerprint"]),
        )

    def _result_for(
        self,
        record: RequestRecord,
        idempotent_replay: bool,
        posted: Iterable[EntryRecord] = (),
    ) -> dict:
        if record.result is not None:
            result = ion_struct(("backfill_result",), list(record.result.items()))
            result["idempotent_replay"] = idempotent_replay
            return result
        plan = record.plan
        if plan is _PlanSentinel:
            plan = self._rebuild_plan(record)
        entries = tuple(posted) if posted else tuple(
            entry for entry in self.entries if entry.request_id == record.request_id
        )
        return result_to_ion(plan, entries, record.version, idempotent_replay)

    def _rebuild_plan(self, record: RequestRecord) -> Plan:
        entries = [e for e in self.entries if e.request_id == record.request_id]
        if record.status is PlanStatus.OK:
            balances = {
                (entry.line.store, entry.line.category): entry.balance_after
                for entry in self.entries
                if entry.version <= record.version
            }
            total_fee = sum((entry.line.fee for entry in entries), ZERO)
            return Plan(
                status=PlanStatus.OK,
                request_id=record.request_id,
                total_fee=total_fee,
                posting_sequence=tuple(entry.line.line_id for entry in entries),
                chosen_options=(),
                projected_balances=balances,
                detail="由历史事件重建的已提交方案",
            )
        return Plan(
            status=record.status,
            request_id=record.request_id,
            total_fee=ZERO,
            posting_sequence=(),
            chosen_options=(),
            projected_balances=dict(self.balances),
            detail="由历史事件重建的被拒方案",
        )


class _PlanSentinelType:
    pass


_PlanSentinel = _PlanSentinelType()
