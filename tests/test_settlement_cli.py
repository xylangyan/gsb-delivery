"""CLI 客户端的端到端集成测试。"""

from decimal import Decimal as D

from settlement.cli import main
from tests.settlement_factories import line_text, request_text, voucher_text


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_cli_full_lifecycle(tmp_path, capsys):
    store = str(tmp_path / "ledger")
    voucher = write(
        tmp_path / "v.ion",
        voucher_text("V1", [
            {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "0.00"}
        ]),
    )
    request = write(
        tmp_path / "r.ion",
        request_text("R1", [line_text("R1-1", "S1", "C1", "10.00")]),
    )

    assert main(["--store", store, "voucher", "--file", voucher]) == 0
    assert "accepted V1" in capsys.readouterr().out

    assert main([
        "--store", store, "opening", "--period", "2026-11",
        "--balance", "S1:C1:50.00",
    ]) == 0

    assert main(["--store", store, "submit", "--file", request]) == 0
    out = capsys.readouterr().out
    assert "PLAN_OK" in out and "idempotent_replay=False" in out

    assert main(["--store", store, "retry", "--file", request]) == 0
    out = capsys.readouterr().out
    assert "idempotent_replay=True" in out

    assert main(["--store", store, "query", "balance",
                 "--store", "S1", "--category", "C1"]) == 0
    assert capsys.readouterr().out.strip() == "40.00"

    assert main(["--store", store, "query", "version",
                 "--version", "1", "--store", "S1", "--category", "C1"]) == 0
    assert capsys.readouterr().out.strip() == "40.00"

    assert main(["--store", store, "query", "request", "--request-id", "R1"]) == 0
    assert "PLAN_OK" in capsys.readouterr().out

    assert main(["--store", store, "query", "entries", "--store", "S1"]) == 0
    assert "R1-1" in capsys.readouterr().out

    assert main(["--store", store, "snapshot"]) == 0
    assert "snapshot written" in capsys.readouterr().out

    assert main(["--store", store, "close", "--period", "2026-11"]) == 0
    assert main(["--store", store, "reopen", "--period", "2026-11"]) == 0


def test_cli_binary_output_has_ivm(tmp_path, monkeypatch):
    import sys
    from io import BytesIO

    store = str(tmp_path / "ledger")
    voucher = write(
        tmp_path / "v.ion",
        voucher_text("V1", [
            {"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "0.00"}
        ]),
    )
    request = write(
        tmp_path / "r.ion",
        request_text("R1", [line_text("R1-1", "S1", "C1", "10.00")]),
    )
    main(["--store", store, "voucher", "--file", voucher])
    main(["--store", store, "opening", "--period", "2026-11", "--balance", "S1:C1:50.00"])

    buffer = BytesIO()

    class FakeStdout:
        def write(self, text):
            return buffer.write(text.encode("utf-8"))

        def flush(self):
            buffer.flush()

        @property
        def buffer_view(self):
            return buffer

    fake = FakeStdout()
    fake.buffer = buffer
    monkeypatch.setattr(sys, "stdout", fake)
    assert main(["--store", store, "submit", "--file", request, "--binary"]) == 0
    assert buffer.getvalue()[:4] == b"\xe0\x01\x00\xea"


def test_cli_reports_validation_error_with_nonzero_exit(tmp_path):
    store = str(tmp_path / "ledger")
    broken = write(
        tmp_path / "broken.ion",
        voucher_text(
            "V1",
            [{"line_id": "L1", "store": "S1", "category": "C1", "approved": None, "actual": "10.00"}],
            store_subtotals={"S1": "11.00"},
        ),
    )
    code = main(["--store", store, "voucher", "--file", broken])
    assert code == 2
