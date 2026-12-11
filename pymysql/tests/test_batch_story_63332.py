"""Story-driven offline checks for the byte-budgeted recoverable batch entry.

These tests replay the four scenarios described for GSB1109-PERSONAL-63332:

* a 96-byte receiver ceiling with an over-quota multibyte/escaped row that is
  rejected with its original key while later rows complete;
* a 128-byte ceiling where exactly 128 bytes is accepted and 129 rejected;
* the keys 13/14/15 revision incident with a lost acknowledgement and a late
  redelivery of revision 3 that must not roll revision 4 (``new``) backwards;
* the 10,000 short-row performance comparison (fewer than 2,500 write round
  trips and bounded resident batch content).

No MySQL server is required: the receiver is a small cursor-like fake that
captures the exact SQL bodies and keeps the durable business table.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Callable

import pytest

import pymysql
from pymysql.batch import (
    REASON_BODY_TOO_LARGE,
    REASON_STALE_REVISION,
    BatchItem,
    BatchLedger,
    BatchWriter,
    BytePacker,
    sql_body_byte_length,
)
from pymysql.cursors import Cursor


def decode_sql_literal(token: str) -> Any:
    if token == "NULL":
        return None
    if token and token[0] == "'" and token[-1] == "'":
        body = token[1:-1]
        out: list[str] = []
        escaped = False
        for char in body:
            if escaped:
                mapping = {
                    "0": "\0",
                    "n": "\n",
                    "r": "\r",
                    "Z": "\x1a",
                    "\\": "\\",
                    "'": "'",
                    '"': '"',
                }
                out.append(mapping.get(char, char))
                escaped = False
            elif char == "\\":
                escaped = True
            else:
                out.append(char)
        return "".join(out)
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    return token


def parse_insert_rows(sql: str) -> list[tuple[Any, ...]]:
    """Parse the controlled multi-row INSERT shape produced by pymysql.batch."""
    values = sql.split("VALUES ", 1)[1]
    tuples: list[str] = []
    depth = 0
    current = ""
    in_string = False
    escaped = False
    for char in values:
        if in_string:
            current += char
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "'":
                in_string = False
            continue
        if char == "'":
            in_string = True
            current += char
            continue
        if char == "(":
            depth += 1
        if char == ")":
            depth -= 1
            current += char
            if depth == 0:
                tuples.append(current)
                current = ""
            continue
        if depth > 0:
            current += char

    rows = []
    for tuple_text in tuples:
        inner = tuple_text[1:-1]
        tokens: list[str] = []
        current_token = ""
        in_string = False
        escaped = False
        for char in inner:
            if in_string:
                current_token += char
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == "'":
                    in_string = False
                continue
            if char == "'":
                in_string = True
                current_token += char
                continue
            if char == ",":
                tokens.append(current_token)
                current_token = ""
                continue
            current_token += char
        tokens.append(current_token)
        rows.append(tuple(decode_sql_literal(token) for token in tokens))
    return rows


class RecordingReceiver:
    """Cursor-like receiver that enforces nothing but records every SQL body."""

    def __init__(
        self, *, with_revision: bool = False, failure: Callable | None = None
    ) -> None:
        self.with_revision = with_revision
        self.failure = failure
        self.all_sql: list[str] = []
        self.insert_sql: list[str] = []
        self.table: dict[Any, tuple[Any, ...]] = {}
        self.commits = 0
        self.connection = self
        self._rows: list[list[Any]] = []

    def execute(self, sql: str, args: Any = None) -> int:
        self.all_sql.append(sql)
        stripped = sql.lstrip().upper()
        if stripped.startswith("SELECT"):
            if self.with_revision:
                self._rows = [[key, row[0], row[1]] for key, row in self.table.items()]
            else:
                self._rows = [[key, row[1]] for key, row in self.table.items()]
            return len(self._rows)

        self.insert_sql.append(sql)
        rows = parse_insert_rows(sql)
        for row in rows:
            if self.with_revision:
                key, revision, remark = row
                self.table[key] = (revision, remark)
            else:
                key, remark = row
                self.table[key] = (1, remark)
        if self.failure is not None:
            self.failure(sql, rows, self)
        return len(rows)

    def fetchall(self) -> list[list[Any]]:
        return [list(row) for row in self._rows]

    def commit(self) -> None:
        self.commits += 1


def singleton_body_length(
    limit: int, remark: str, *, key: int = 1, revision: int | None = None
) -> int:
    packer = BytePacker(
        max_sql_bytes=limit,
        table="material",
        revision_column="revision" if revision is not None else None,
    )
    item = pymysql.batch.BatchItem(
        key=key,
        remark=remark,
        revision=revision if revision is not None else 1,
    )
    return sql_body_byte_length(packer.prefix + packer.fragment_for(item))


class TestByteAccounting:
    def test_utf8_bytes_not_character_count(self) -> None:
        remark = "😀表情与引号'\"和换行\n以及反斜杠\\\\"
        char_length = len(remark)
        body = singleton_body_length(10_000, remark)
        assert body > char_length
        assert body == len(
            (
                "INSERT INTO material (key,remark) VALUES "
                + BytePacker(max_sql_bytes=10_000, table="material").fragment_for(
                    pymysql.batch.BatchItem(1, remark)
                )
            ).encode("utf-8")
        )

    def test_exactly_limit_is_inclusive(self) -> None:
        for limit in (96, 128):
            length = None
            for count in range(0, 400):
                candidate = singleton_body_length(limit, "x" * count)
                if candidate == limit:
                    length = count
                    break
            assert length is not None
            assert singleton_body_length(limit, "x" * length) == limit
            assert singleton_body_length(limit, "x" * (length + 1)) == limit + 1


class TestReplay96:
    def test_oversized_row_rejected_with_original_key_and_rest_complete(
        self, tmp_path: Path
    ) -> None:
        big_remark = "😀" * 24 + "'\"\\\n\t" * 12
        assert len(big_remark.encode("utf-8")) > 96

        receiver = RecordingReceiver()
        ledger_path = tmp_path / "replay96-ledger.db"
        writer = BatchWriter(receiver, 96, ledger_path=ledger_path)
        rows: list[dict[str, Any]] = [
            {"key": key, "remark": "short"} for key in range(1, 7)
        ]
        rows.insert(3, {"key": 9999, "remark": big_remark})
        rows.extend({"key": key, "remark": "after"} for key in range(7, 11))

        result = writer.write(rows)

        assert result.status == "completed"
        assert result.completed is True
        assert result.total == 11
        assert result.rejected_count == 1
        assert result.round_trips == len(receiver.insert_sql)
        assert all(sql_body_byte_length(sql) <= 96 for sql in receiver.insert_sql)

        assert len(result.rejections) == 1
        rejection = result.rejections[0]
        assert rejection.key == 9999
        assert rejection.original_key == 9999
        assert rejection.business_key == 9999
        assert rejection.reason == REASON_BODY_TOO_LARGE
        assert rejection.limit == 96
        assert rejection.body_length > 96
        assert rejection["key"] == 9999
        assert rejection["reason"] == REASON_BODY_TOO_LARGE
        assert rejection["actual_body_length"] == rejection.body_length

        assert 9999 not in receiver.table
        assert set(receiver.table) == set(range(1, 11))
        assert receiver.table[4] == (1, "short")
        assert receiver.table[10] == (1, "after")

        assert len(result.receipts) == len(receiver.insert_sql)
        for receipt, sql in zip(result.receipts, receiver.insert_sql):
            assert receipt.body_length == sql_body_byte_length(sql)
            assert receipt.actual_body_length == receipt.body_length
            assert receipt.committed_progress >= 1
        assert result.committed_progress == 10

        persisted = writer.rejections()
        assert len(persisted) == 1
        assert persisted[0]["business_key"] == "9999"
        assert persisted[0]["reason"] == REASON_BODY_TOO_LARGE
        assert persisted[0]["body_length"] == rejection.body_length
        assert persisted[0]["byte_limit"] == 96

        writer.close()
        with BatchLedger(ledger_path) as ledger:
            stored = ledger.rejections()
            assert stored[0]["business_key"] == "9999"
            assert stored[0]["reason"] == REASON_BODY_TOO_LARGE
            assert stored[0]["body_length"] == rejection.body_length
            assert stored[0]["byte_limit"] == 96


class TestBoundary128:
    def test_128_accepted_129_single_row_rejected(self) -> None:
        accepted_count = None
        for count in range(0, 200):
            if singleton_body_length(128, "x" * count) == 128:
                accepted_count = count
                break
        assert accepted_count is not None
        assert singleton_body_length(128, "x" * (accepted_count + 1)) == 129

        receiver = RecordingReceiver()
        writer = BatchWriter(receiver, 128)
        result = writer.write(
            [
                {"key": 1, "remark": "x" * accepted_count},
                {"key": 2, "remark": "x" * (accepted_count + 1)},
            ]
        )

        assert result.status == "completed"
        assert len(receiver.insert_sql) == 1
        assert sql_body_byte_length(receiver.insert_sql[0]) == 128
        assert result.receipts[0].body_length == 128
        assert receiver.table == {1: (1, "x" * accepted_count)}

        assert len(result.rejections) == 1
        rejected = result.rejections[0]
        assert rejected.key == 2
        assert rejected.body_length == 129
        assert rejected.limit == 128

        alias_writer = BatchWriter(RecordingReceiver(), max_body_bytes=128)
        assert alias_writer.max_sql_bytes == 128
        alias_writer.close()


class TestRecoveryIncident:
    def _build_ledger_with_prior_quota_rejection(self, tmp_path: Path) -> Path:
        ledger_path = tmp_path / "batch-ledger.db"
        quota_receiver = RecordingReceiver()
        quota_writer = BatchWriter(quota_receiver, 96, ledger_path=ledger_path)
        big = "多字节😀字符" * 8 + "'\"\\\n" * 6
        quota_writer.write(
            [{"key": 4242, "remark": big}, {"key": 4243, "remark": "ok"}]
        )
        quota_writer.close()
        with BatchLedger(ledger_path) as ledger:
            assert ledger.rejections()[0]["business_key"] == "4242"
        return ledger_path

    def test_lost_ack_and_late_stale_redelivery(self, tmp_path: Path) -> None:
        ledger_path = self._build_ledger_with_prior_quota_rejection(tmp_path)

        receiver = RecordingReceiver(with_revision=True)
        receiver.table = {
            13: (1, "thirteen"),
            14: (4, "new"),
        }

        archive = [
            {"key": 13, "revision": 1, "remark": "thirteen"},
            {"key": 14, "revision": 3, "remark": "old"},
            {"key": 14, "revision": 4, "remark": "new"},
            {"key": 15, "revision": 1, "remark": "fifteen"},
            {"key": 14, "revision": 3, "remark": "old"},
        ]

        writer = BatchWriter(
            receiver,
            128,
            revision_column="revision",
            ledger_path=ledger_path,
            job_id="incident-63332",
        )
        result = writer.recover(archive)

        assert result.status == "completed"
        assert result.error is None
        assert receiver.table == {
            13: (1, "thirteen"),
            14: (4, "new"),
            15: (1, "fifteen"),
        }
        assert set(receiver.table) == {13, 14, 15}
        assert result.committed_progress == 3
        assert len(writer.current_records()) == 3

        write_sql = [sql for sql in receiver.insert_sql]
        assert len(write_sql) == 1
        assert "15" in write_sql[0] and "fifteen" in write_sql[0]
        assert all(sql_body_byte_length(sql) <= 128 for sql in write_sql)
        assert not any(
            "old" in sql
            for sql in receiver.all_sql
            if not sql.lstrip().upper().startswith("SELECT")
        )

        recovered = [receipt for receipt in result.receipts if receipt.recovered]
        assert [receipt.keys for receipt in recovered] == [[13], [14]]
        rev4_receipt = next(receipt for receipt in recovered if receipt.keys == [14])
        assert rev4_receipt.status == "recovered_confirmed"
        assert rev4_receipt.revisions == [4]
        expected_rev4_length = (
            BytePacker(max_sql_bytes=128, table="material", revision_column="revision")
            .singleton_plan(BatchItem(key=14, remark="new", revision=4))
            .body_length
        )
        assert rev4_receipt.body_length == expected_rev4_length
        assert rev4_receipt["status"] == "recovered_confirmed"
        assert [
            receipt.keys for receipt in result.receipts if not receipt.recovered
        ] == [[15]]

        stale_keys = [
            (item.key, item.incoming_revision, item.current_revision)
            for item in result.superseded
        ]
        assert (14, 3, 4) in stale_keys
        late = result.superseded[-1]
        assert (
            late.key == 14
            and late.incoming_revision == 3
            and late.current_revision == 4
        )
        assert late.reason == REASON_STALE_REVISION
        assert result.receipts.index(rev4_receipt) == 1

        assert writer.rejections()
        queryable = writer.rejections()
        assert any(
            row["business_key"] == "4242" and row["reason"] == REASON_BODY_TOO_LARGE
            for row in queryable
        )
        writer.close()

        replay_receiver = receiver
        replay_writer = BatchWriter(
            replay_receiver,
            128,
            revision_column="revision",
            ledger_path=ledger_path,
            job_id="incident-63332-replay",
        )
        before = len(replay_receiver.insert_sql)
        replay_result = replay_writer.recover(archive)
        assert replay_result.status == "completed"
        assert len(replay_receiver.insert_sql) == before
        assert replay_receiver.table[14] == (4, "new")
        assert replay_result.committed_progress == 3
        replay_writer.close()

        with BatchLedger(ledger_path) as ledger:
            reasons = {
                (row["business_key"], row["reason"]) for row in ledger.rejections()
            }
            assert ("4242", REASON_BODY_TOO_LARGE) in reasons

    def test_disconnect_mid_run_is_not_reported_complete(self) -> None:
        def lose_ack_on_revision4(
            sql: str, rows: list[tuple[Any, ...]], receiver: RecordingReceiver
        ) -> None:
            if any(row[0] == 14 for row in rows):
                raise pymysql.err.OperationalError(
                    2013, "Lost connection to MySQL server during query"
                )

        receiver = RecordingReceiver(with_revision=True, failure=lose_ack_on_revision4)
        writer = BatchWriter(receiver, 67, revision_column="revision")
        archive = [
            {"key": 13, "revision": 1, "remark": "thirteen"},
            {"key": 14, "revision": 4, "remark": "new"},
            {"key": 15, "revision": 1, "remark": "fifteen"},
        ]
        result = writer.write(archive)

        assert result.status == "interrupted"
        assert result.completed is False
        assert "Lost connection" in (result.error or "")
        assert result.interrupted_batch_seq == 1
        assert result.committed_progress == 1
        assert receiver.table == {
            13: (1, "thirteen"),
            14: (4, "new"),
        }
        assert len(receiver.insert_sql) == 2
        writer.close()

        recovery_receiver = RecordingReceiver(with_revision=True)
        recovery_receiver.table = dict(receiver.table)
        recovery = BatchWriter(
            recovery_receiver, 67, revision_column="revision"
        ).recover(archive)
        assert recovery.status == "completed"
        assert recovery_receiver.table == {
            13: (1, "thirteen"),
            14: (4, "new"),
            15: (1, "fifteen"),
        }
        assert recovery.committed_progress == 3
        assert len(recovery_receiver.insert_sql) == 1
        assert "15" in recovery_receiver.insert_sql[0]


class TestPerformance10k:
    def test_ten_thousand_short_rows_round_trips_and_buffer(self) -> None:
        receiver = RecordingReceiver()
        writer = BatchWriter(
            receiver, 128, table="material", key_column="key", remark_column="remark"
        )
        rows = [{"key": key, "remark": "x"} for key in range(1, 10_001)]

        result = writer.write(rows)

        assert result.status == "completed"
        insert_count = len(receiver.insert_sql)
        assert insert_count < 2500, insert_count
        assert result.round_trips == insert_count
        assert all(sql_body_byte_length(sql) <= 128 for sql in receiver.insert_sql)
        assert len(receiver.table) == 10_000
        assert all(receiver.table[key] == (1, "x") for key in range(1, 10_001))
        assert result.committed_progress == 10_000

        assert writer.meter.peak_pending_bytes <= 128
        assert writer.meter.peak_candidate_bytes <= 2 * 128
        assert writer.peak_resident_bytes <= 2 * 128

        per_batch = [len(parse_insert_rows(sql)) for sql in receiver.insert_sql]
        assert sum(per_batch) == 10_000
        assert max(per_batch) >= 4


class TestArchiveFiles:
    def test_csv_chinese_headers_numeric_keys_and_embedded_newline(
        self, tmp_path: Path
    ) -> None:
        csv_path = tmp_path / "incoming.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["业务键", "修订", "备注"])
            writer.writerow([21, 1, "csv-ok"])
            writer.writerow([22, 2, "引号'和\n换行\""])

        receiver = RecordingReceiver(with_revision=True)
        writer = BatchWriter(
            receiver,
            128,
            revision_column="revision",
            ledger_path=tmp_path / "ledger.db",
        )
        result = writer.write(csv_path)

        assert result.status == "completed"
        assert result.total == 2
        assert result.written_items == 2
        assert receiver.table[21] == (1, "csv-ok")
        assert receiver.table[22] == (2, "引号'和\n换行\"")
        assert all(sql_body_byte_length(sql) <= 128 for sql in receiver.insert_sql)
        writer.close()

    def test_jsonl_chinese_alias_recovery(self, tmp_path: Path) -> None:
        jsonl_path = tmp_path / "incoming.jsonl"
        records = [
            {"业务键": 13, "修订": 1, "备注": "thirteen"},
            {"业务键": 14, "修订": 4, "备注": "new"},
            {"业务键": 15, "修订": 1, "备注": "fifteen"},
            {"业务键": 14, "修订": 3, "备注": "old"},
        ]
        jsonl_path.write_text(
            "\n".join(json.dumps(record, ensure_ascii=False) for record in records),
            encoding="utf-8",
        )

        receiver = RecordingReceiver(with_revision=True)
        receiver.table = {13: (1, "thirteen"), 14: (4, "new")}
        writer = BatchWriter(
            receiver,
            128,
            revision_column="revision",
            ledger_path=tmp_path / "ledger.db",
        )
        result = writer.recover(jsonl_path)

        assert result.status == "completed"
        assert result.committed_progress == 3
        assert receiver.table == {
            13: (1, "thirteen"),
            14: (4, "new"),
            15: (1, "fifteen"),
        }
        assert len(result.superseded) == 1
        assert result.superseded[0].key == 14
        assert result.superseded[0].incoming_revision == 3
        writer.close()


class TestLegacySingleEntryUnchanged:
    def test_cursor_execute_still_mogrifies_and_raises_original_error(self) -> None:
        from pymysql.converters import escape_item

        class LegacyConnection:
            encoding = "utf8"

            def escape(self, value: Any) -> str:
                return escape_item(value, self.encoding)

        cursor = Cursor(LegacyConnection())
        captured: dict[str, str] = {}

        def fake_query(query: str) -> int:
            captured["query"] = query
            return 7

        cursor._query = fake_query  # type: ignore[method-assign]
        affected = cursor.execute(
            "INSERT INTO material (`key`, remark) VALUES (%s, %s)",
            (1, "a'b\n"),
        )
        assert affected == 7
        assert captured["query"] == (
            "INSERT INTO material (`key`, remark) VALUES (1, 'a\\'b\\n')"
        )

        with pytest.raises(pymysql.err.ProgrammingError) as exc_info:
            cursor.execute("SELECT %s", (1, 2))
        assert "not all arguments converted" in str(exc_info.value)
        cursor.close()

    def test_package_exports_are_additive(self) -> None:
        assert pymysql.BatchWriter is BatchWriter
        assert callable(pymysql.batch_write)
        assert callable(pymysql.recover_batch)
        from pymysql.batch_writer import BatchWriter as WriterAlias
        from pymysql.batch_import import batch_write as import_alias
        from pymysql.batch_importer import BatchImporter

        assert WriterAlias is BatchWriter
        assert import_alias is pymysql.batch_write
        assert BatchImporter is BatchWriter

    def test_cursor_batch_write_method_delegates_to_engine(self) -> None:
        receiver = RecordingReceiver()
        cursor = Cursor(object())
        cursor._query = receiver.execute  # type: ignore[method-assign]
        cursor.fetchall = receiver.fetchall  # type: ignore[assignment]

        result = cursor.batch_write(
            [{"key": 1, "remark": "x"}, {"key": 2, "remark": "y"}],
            max_sql_bytes=128,
        )

        assert result.status == "completed"
        assert len(receiver.insert_sql) == 1
        assert receiver.table == {1: (1, "x"), 2: (1, "y")}
        assert Cursor.write_batch is Cursor.batch_write
        cursor.close()

    def test_connection_batch_write_method_delegates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pymysql.batch as batch_module

        captured: dict[str, Any] = {}

        class FakeWriter:
            def __init__(self, target: Any, max_sql_bytes: int, **options: Any) -> None:
                captured["target"] = target
                captured["max_sql_bytes"] = max_sql_bytes
                captured["options"] = options

            def write(self, records: Any) -> str:
                captured["records"] = records
                return "delegated"

        monkeypatch.setattr(batch_module, "BatchWriter", FakeWriter)
        connection = pymysql.connections.Connection.__new__(
            pymysql.connections.Connection
        )
        records = [{"key": 1, "remark": "x"}]
        assert (
            connection.batch_write(records, max_sql_bytes=96, table="material")
            == "delegated"
        )
        assert captured["max_sql_bytes"] == 96
        assert captured["options"]["table"] == "material"
        assert captured["records"] is records
        assert captured["target"] is connection
