"""Real ClickHouse server path for the Time64(9) scenario.

Provisions the same block layout used by the offline demo, reads the native Int64
ticks and Nullable bitmap through clickhouse-connect (HTTP transport carrying
ClickHouse Native blocks), reads server ``toString`` strings and safe Python
object subsets, and writes every approved nine-digit string back through SQL
string literals so the SERVER parses it into ``Nullable(Time64(9))`` again.
The read-back ticks must equal the original ticks.

A live server needs ClickHouse 26.x with the Time/Time64 type setting
``enable_time_time64_type=1`` (the repository integration tests pin 26.10).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from time64_signoff.artifacts import write_json
from time64_signoff.core import (
    MACHINE_CLOCK,
    MACHINE_DURATION,
    Time64Codec,
    audit_rows,
    rows_from_matrix,
)
from time64_signoff.fixtures import (
    BLOCK_LONG,
    BLOCK_MAIN,
    BLOCK_SECOND,
    MAIN_MATRIX,
    SECOND_BLOCK_MATRIX,
    SOURCE_VERSION,
    long_block_matrix,
)
from time64_signoff.protocol import seed_main_column_licenses

TIME64_SETTING = {"enable_time_time64_type": 1}
DEFAULT_DATABASE = "time64_signoff"
COLUMN_TABLE = "time64_signoff_column"
WRITEBACK_TABLE = "time64_signoff_string_writeback"


def _quote_sql_string(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def connect_client(host: str, port: int, username: str, password: str, database: str):
    from clickhouse_connect import get_client

    client = get_client(
        host=host,
        port=port,
        username=username,
        password=password,
        database=database,
        connect_timeout=5,
        send_receive_timeout=30,
    )
    try:
        client.set_client_setting("enable_time_time64_type", 1)
    except Exception:  # noqa: BLE001 - older clients may not expose the setter
        pass
    return client


def _read_block_ticks(client: Any, database: str, block_id: str) -> list[dict[str, Any]]:
    table = f"{database}.{COLUMN_TABLE}"
    result = client.query(
        f"SELECT block_id, phys_row, case_id, val, isNull(val) AS null_bitmap FROM {table} "
        "WHERE block_id = {block:String} ORDER BY phys_row",
        parameters={"block": block_id},
        query_formats={"Time64": "int"},
        settings=TIME64_SETTING,
    )
    rows: list[dict[str, Any]] = []
    for block, phys_row, case_id, value, null_bitmap in result.result_rows:
        tick = None if value is None else int(value)
        bitmap = int(null_bitmap)
        if (tick is None) != bool(bitmap):
            raise RuntimeError(f"Nullable bitmap mismatch for {block_id} physical_row {phys_row}: int value={value!r}, isNull={bitmap}")
        rows.append(
            {
                "block_id": block,
                "physical_row": int(phys_row),
                "case_id": case_id,
                "tick": tick,
                "null_bitmap": bitmap,
            }
        )
    return rows


def _read_server_strings(client: Any, database: str, block_id: str) -> dict[int, str | None]:
    table = f"{database}.{COLUMN_TABLE}"
    result = client.query(
        f"SELECT phys_row, toString(val) FROM {table} WHERE block_id = {{block:String}} ORDER BY phys_row",
        parameters={"block": block_id},
        settings=TIME64_SETTING,
    )
    return {int(phys_row): (None if text is None else str(text)) for phys_row, text in result.result_rows}


def _read_safe_clock_objects(client: Any, database: str) -> list[Any]:
    table = f"{database}.{COLUMN_TABLE}"
    result = client.query(
        f"SELECT phys_row, val FROM {table} WHERE block_id = '{BLOCK_MAIN}' AND phys_row IN (0, 5) ORDER BY phys_row",
        query_formats={"Time64": "time"},
        settings=TIME64_SETTING,
    )
    return [[int(phys_row), repr(value)] for phys_row, value in result.result_rows]


def run_live_demo(
    output_dir: str | Path = "signoff_output",
    *,
    host: str = "localhost",
    port: int = 8123,
    username: str = "default",
    password: str = "",
    database: str = DEFAULT_DATABASE,
) -> dict[str, Any]:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    codec = Time64Codec()
    client = connect_client(host, port, username, password, database)
    server_version = str(client.command("SELECT version()"))

    client.command(f"CREATE DATABASE IF NOT EXISTS {database}", settings=TIME64_SETTING)
    column_table = f"{database}.{COLUMN_TABLE}"
    writeback_table = f"{database}.{WRITEBACK_TABLE}"
    client.command(f"DROP TABLE IF EXISTS {column_table} SYNC", settings=TIME64_SETTING)
    client.command(f"DROP TABLE IF EXISTS {writeback_table} SYNC", settings=TIME64_SETTING)
    ddl = (
        f"CREATE TABLE {column_table} ("
        "source_version LowCardinality(String), "
        "block_id LowCardinality(String), "
        "phys_row UInt32, "
        "case_id LowCardinality(String), "
        "val Nullable(Time64(9))"
        ") ENGINE = MergeTree ORDER BY (block_id, phys_row)"
    )
    client.command(ddl, settings=TIME64_SETTING)
    client.command(
        f"CREATE TABLE {writeback_table} ("
        "source_version LowCardinality(String), block_id LowCardinality(String), "
        "phys_row UInt32, case_id LowCardinality(String), val Nullable(Time64(9))"
        f") ENGINE = MergeTree ORDER BY (block_id, phys_row)",
        settings=TIME64_SETTING,
    )

    insert_specs = [
        (BLOCK_MAIN, MAIN_MATRIX),
        (BLOCK_SECOND, SECOND_BLOCK_MATRIX),
        (BLOCK_LONG, long_block_matrix()),
    ]
    column_names = ["source_version", "block_id", "phys_row", "case_id", "val"]
    for block_id, matrix in insert_specs:
        block_rows = [(SOURCE_VERSION, block_id, phys_row, case_id, tick) for phys_row, (case_id, tick) in enumerate(matrix)]
        client.insert(
            column_table,
            block_rows,
            column_names=column_names,
            settings=TIME64_SETTING,
        )

    readback: dict[str, Any] = {}
    for block_id, matrix in insert_specs:
        tick_rows = _read_block_ticks(client, database, block_id)
        expected = [tick for _, tick in matrix]
        actual = [item["tick"] for item in tick_rows]
        if actual != expected:
            raise RuntimeError(
                f"native int read-back mismatch for {block_id}: "
                f"first diff at {next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b), 'length')}"
            )
        strings = _read_server_strings(client, database, block_id)
        readback[block_id] = {
            "ticks_and_null_bitmap": tick_rows,
            "server_toString": strings,
            "native_int_readback_matches_fixture": True,
        }

    safe_clock_objects = _read_safe_clock_objects(client, database)

    main_rows = rows_from_matrix(SOURCE_VERSION, BLOCK_MAIN, MAIN_MATRIX)
    licenses = seed_main_column_licenses(SOURCE_VERSION)
    view = audit_rows(main_rows, licenses, codec)
    write_json(output / "live_cert_view.json", view.to_dict())

    writeback_results: list[dict[str, Any]] = []
    for record in view.rows:
        for machine in (MACHINE_CLOCK, MACHINE_DURATION):
            verdict = record.verdict_for(machine)
            if verdict.decision != "released_string" or record.string_reading is None:
                continue
            text = record.string_reading.text
            phys_row = record.row.phys_row
            case_id = record.row.case_id or ""
            original_tick = record.row.tick
            client.command(
                f"INSERT INTO {writeback_table} "
                "(source_version, block_id, phys_row, case_id, val) VALUES "
                f"('{SOURCE_VERSION}', '{BLOCK_MAIN}', {phys_row}, {_quote_sql_string(case_id)}, "
                f"{_quote_sql_string(text)})",
                settings=TIME64_SETTING,
            )
            verify = client.query(
                f"SELECT val, toString(val) FROM {writeback_table} "
                "WHERE block_id = {block:String} AND phys_row = {row:UInt32} "
                "ORDER BY val",
                parameters={"block": BLOCK_MAIN, "row": phys_row},
                query_formats={"Time64": "int"},
                settings=TIME64_SETTING,
            )
            parsed_ticks = [None if value is None else int(value) for value, _ in verify.result_rows]
            server_texts = [None if text_value is None else str(text_value) for _, text_value in verify.result_rows]
            tick_match = original_tick in parsed_ticks
            writeback_results.append(
                {
                    "machine": machine,
                    "license_id": verdict.license_id,
                    "physical_row": phys_row,
                    "case_id": case_id,
                    "submitted_string_9_decimals": text,
                    "original_tick": original_tick,
                    "writeback_ticks_from_server": parsed_ticks,
                    "server_canonical_strings": server_texts,
                    "same_tick_writeback": tick_match,
                    "server_string_matches_submitted": text in server_texts,
                }
            )
    write_json(output / "live_string_writeback.json", writeback_results)
    write_json(
        output / "live_readback.json",
        {
            "server_version": server_version,
            "host": host,
            "port": port,
            "database": database,
            "safe_clock_object_reads": safe_clock_objects,
            "blocks": readback,
        },
    )

    all_writeback_ok = all(item["same_tick_writeback"] for item in writeback_results)
    report_lines = [
        "# 真实 ClickHouse 通路核签结果",
        "",
        f"- server version: `{server_version}` @ `{host}:{port}` database `{database}`",
        f"- 设置 `enable_time_time64_type=1`；三张块（小列六行、第二块六行、长块 {len(long_block_matrix())} 行）"
        "已用原生 Int64 ticks + Nullable 位图写入并按 `query_formats={'Time64':'int'}` 读回，全部与造值一致。",
        f"- 安全子集钟点对象读取（0、2000）: {safe_clock_objects}",
        f"- 字符串按原库 SQL 字面量写回 {len(writeback_results)} 个已签发格，同一 ticks 全部成立: {all_writeback_ok}",
        "",
        "| 机器 | 物理行 | 字符串 | 原 tick | 库写回 ticks | 一致 |",
        "|---|---:|---|---:|---|---|",
    ]
    for item in writeback_results:
        report_lines.append(
            f"| {item['machine']} | {item['physical_row']} | `{item['submitted_string_9_decimals']}` | "
            f"{item['original_tick']} | {item['writeback_ticks_from_server']} | {item['same_tick_writeback']} |"
        )
    (output / "live_report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    return {
        "server_version": server_version,
        "native_readback_matches": True,
        "string_writeback_count": len(writeback_results),
        "string_writeback_all_same_tick": all_writeback_ok,
        "writeback_results": writeback_results,
    }
