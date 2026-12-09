"""账本服务：幂等重试、丢包不重账、崩溃恢复、封版重开与历史版本查询。"""

from decimal import Decimal as D

import pytest

from settlement import LedgerService, PlanStatus
from settlement.errors import PeriodClosedError, RequestConflictError
from settlement.ionio import dump_one, load_one
from tests.settlement_factories import line_text, request_text, voucher_text


@pytest.fixture()
def service(tmp_path):
    svc = LedgerService(tmp_path)
    rows = [
        {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "0.00"},
    ]
    svc.ingest_voucher(voucher_text("V1", rows))
    svc.set_opening_balances(
        "2026-11",
        {("S1", "C1"): D("50.00"), ("S2", "C1"): D("50.00")},
    )
    return svc


def request(request_id, line_id, actual, **kwargs):
    return request_text(request_id, [line_text(line_id, "S1", "C1", actual, **kwargs)])


def test_submit_posts_each_line_as_authorized_entry(service):
    result = service.submit_backfill(request("R1", "R1-1", "10.00"))
    assert result["status"] == PlanStatus.OK.value
    assert len(result["posted"]) == 1
    assert result["posted"][0]["balance_after"] == D("40.00")
    assert service.version == 1
    assert service.get_balance("S1", "C1") == D("40.00")


def test_retry_returns_same_result_and_does_not_double_post(service):
    text = request("R1", "R1-1", "10.00")
    first = service.submit_backfill(text)
    second = service.submit_backfill(text)

    assert first["status"] == second["status"] == PlanStatus.OK.value
    assert second["idempotent_replay"] is True
    assert len(service.history()) == 1
    assert service.get_balance("S1", "C1") == D("40.00")


def test_same_request_id_with_different_payload_conflicts(service):
    service.submit_backfill(request("R1", "R1-1", "10.00"))
    with pytest.raises(RequestConflictError):
        service.submit_backfill(request("R1", "R1-2", "11.00"))


def test_rejected_request_is_idempotent_and_posts_nothing(service):
    infeasible = request("R2", "R2-1", "999.00")
    first = service.submit_backfill(infeasible)
    second = service.submit_backfill(infeasible)
    assert first["status"] == PlanStatus.INFEASIBLE.value
    assert second["idempotent_replay"] is True
    assert service.history() == ()
    assert service.get_balance("S1", "C1") == D("50.00")


def test_unauthorized_result_is_distinguishable_and_posts_nothing(service):
    text = request_text("R3", [
        line_text("R3-1", "S1", "C1", "60.00"),
        line_text("R3-2", "S1", "C1", "-60.00", corrects="R3-1"),
    ])
    result = service.submit_backfill(text)
    assert result["status"] == PlanStatus.UNAUTHORIZED.value
    assert result["violations"] == []
    assert len(result["blocks"]) == 1
    assert service.history() == ()


def test_closed_period_rejects_new_posting_but_reopen_allows_it(service):
    service.close_period("2026-11")
    with pytest.raises(PeriodClosedError):
        service.submit_backfill(request("R9", "R9-1", "5.00"))
    service.reopen_period("2026-11")
    result = service.submit_backfill(request("R9", "R9-1", "5.00"))
    assert result["status"] == PlanStatus.OK.value


def test_reopen_is_idempotent(service):
    service.reopen_period("2026-11")
    assert "2026-11" not in service.closed_periods


def test_restart_restores_balances_entries_and_requests(tmp_path, service):
    text = request("R1", "R1-1", "10.00")
    service.submit_backfill(text)
    service.submit_backfill(request("R2", "R2-1", "5.00"))
    before = service.get_balance("S1", "C1")

    restarted = LedgerService(tmp_path)
    assert restarted.get_balance("S1", "C1") == before == D("35.00")
    assert len(restarted.history()) == 2
    replayed = restarted.submit_backfill(text)
    assert replayed["idempotent_replay"] is True
    assert len(restarted.history()) == 2
    assert restarted.get_request("R1").status is PlanStatus.OK


def test_historical_balance_is_queryable_by_version(service):
    assert service.get_balance_at_version("S1", "C1", 0) == D("50.00")
    service.submit_backfill(request("R1", "R1-1", "10.00"))
    service.submit_backfill(request("R2", "R2-1", "5.00"))
    service.submit_backfill(request("R3", "R3-1", "20.00"))

    assert service.get_balance_at_version("S1", "C1", 1) == D("40.00")
    assert service.get_balance_at_version("S1", "C1", 2) == D("35.00")
    assert service.get_balance_at_version("S1", "C1", 3) == D("15.00")
    assert service.get_balance_at_version("S1", "C1", 99) == D("15.00")


def test_opening_balance_survives_snapshot_and_restart(tmp_path, service):
    service.submit_backfill(request("R1", "R1-1", "10.00"))
    service.create_snapshot()
    restarted = LedgerService(tmp_path)
    assert restarted.get_balance_at_version("S1", "C1", 0) == D("50.00")
    assert restarted.get_balance("S1", "C1") == D("40.00")


def test_snapshot_then_restart_keeps_old_versions_and_new_balances(tmp_path, service):
    service.submit_backfill(request("R1", "R1-1", "10.00"))
    service.create_snapshot()
    service.submit_backfill(request("R2", "R2-1", "5.00"))

    restarted = LedgerService(tmp_path)
    assert restarted.get_balance("S1", "C1") == D("35.00")
    assert restarted.get_balance_at_version("S1", "C1", 1) == D("40.00")
    assert len(restarted.history()) == 2
    assert restarted.submit_backfill(request("R1", "R1-1", "10.00"))["idempotent_replay"] is True


def test_binary_request_round_trip_and_binary_response(service):
    text = request("R1", "R1-1", "10.00")
    binary = dump_one(load_one(text), binary=True)
    result = service.submit_backfill(binary)
    assert result["status"] == PlanStatus.OK.value
    response_bytes = dump_one(result, binary=True)
    assert response_bytes[:4] == b"\xe0\x01\x00\xea"
    decoded = load_one(response_bytes)
    assert decoded["request_id"] == "R1"
    assert decoded["posted"][0]["actual"] == D("10.00")


def test_wal_truncation_recovers_without_losing_committed_events(tmp_path, service):
    service.submit_backfill(request("R1", "R1-1", "10.00"))
    wal = tmp_path / "ledger.ion.bin"
    original_size = wal.stat().st_size

    service.store.close()
    with open(wal, "ab") as handle:
        handle.write(b"\xe0\x01\x00\xea\xde\x99\x01\xab")  # 长度前缀损坏的半截帧
    service.store.open_wal()

    restarted = LedgerService(tmp_path)
    assert len(restarted.history()) == 1
    assert restarted.get_balance("S1", "C1") == D("40.00")
    assert wal.stat().st_size == original_size


def test_crash_between_register_and_commit_completes_on_retry(tmp_path, service):
    from settlement.ionio import canonical_fingerprint, ion_struct

    text = request("R1", "R1-1", "10.00")
    pending = ion_struct(("backfill_registered",), [
        ("seq", service._last_seq + 1),
        ("request_id", "R1"),
        ("period", "2026-11"),
        ("fingerprint", canonical_fingerprint(load_one(text))),
        ("submitted_at", "2026-12-09T10:00:00Z"),
    ])
    service.store.append(pending)

    restarted = LedgerService(tmp_path)
    assert restarted.get_request("R1").complete is False
    result = restarted.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value
    assert len(restarted.history()) == 1
    again = restarted.submit_backfill(text)
    assert again["idempotent_replay"] is True


def test_partial_group_frame_is_rolled_back_on_restart(tmp_path, service):
    from settlement.ionio import canonical_fingerprint, ion_struct
    import struct

    text = request("R1", "R1-1", "10.00")
    registered = ion_struct(("backfill_registered",), [
        ("seq", service._last_seq + 1),
        ("request_id", "R1"),
        ("period", "2026-11"),
        ("fingerprint", canonical_fingerprint(load_one(text))),
        ("submitted_at", "2026-12-09T10:00:00Z"),
    ])
    service.store.append(registered)
    wal = tmp_path / "ledger.ion.bin"
    service.store.close()
    # 帧头宣称 1 MiB 但没有负载，模拟组提交写一半后断电。
    with open(wal, "ab") as handle:
        handle.write(struct.pack(">I", 1024 * 1024))
        handle.write(b"\xe0\x01\x00\xea")

    restarted = LedgerService(tmp_path)
    assert restarted.get_request("R1").complete is False
    assert restarted.history() == ()
    assert restarted.get_balance("S1", "C1") == D("50.00")

    result = restarted.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value
    assert len(restarted.history()) == 1
    assert restarted.get_balance("S1", "C1") == D("40.00")


def test_voucher_paper_is_retained_and_queryable_after_restart(tmp_path, service):
    restarted = LedgerService(tmp_path)
    voucher = restarted.get_voucher("V1")
    assert voucher is not None and voucher.voucher_id == "V1"
    binary = restarted.get_voucher_payload("V1", binary=True)
    assert binary[:4] == b"\xe0\x01\x00\xea"


def test_incomplete_request_remains_pending_through_snapshot(tmp_path, service):
    from settlement.ionio import canonical_fingerprint, ion_struct

    text = request("R1", "R1-1", "10.00")
    service.store.append(ion_struct(("backfill_registered",), [
        ("seq", service._last_seq + 1),
        ("request_id", "R1"),
        ("period", "2026-11"),
        ("fingerprint", canonical_fingerprint(load_one(text))),
        ("submitted_at", "2026-12-09T10:00:00Z"),
    ]))
    restarted = LedgerService(tmp_path)
    assert restarted.get_request("R1").complete is False
    restarted.create_snapshot()

    after_snapshot = LedgerService(tmp_path)
    assert after_snapshot.get_request("R1").complete is False
    result = after_snapshot.submit_backfill(text)
    assert result["status"] == PlanStatus.OK.value
    assert after_snapshot.get_balance("S1", "C1") == D("40.00")


def test_entries_can_be_filtered_by_store_and_category(service):
    service.submit_backfill(request_text("R1", [line_text("R1-1", "S1", "C1", "5.00")]))
    service.submit_backfill(request_text("R2", [line_text("R2-1", "S2", "C1", "5.00")]))
    assert len(service.get_entries(store="S2")) == 1
    assert service.get_entries(store="S2")[0].line.store == "S2"
    assert len(service.get_entries(category="C9")) == 0
