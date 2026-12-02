#!/usr/bin/env python3
"""
端到端核验：sqlite-transform `lambda --multi --only-changed` 增量写模式。

场景（对应任务验收要求）：
  * 本地 stock 表两行行货，available/held 均为 INTEGER，CHECK(available+held=10)，
    初值都是 6/4；held 上挂真实的 AFTER UPDATE OF 触发器，写持久通知表。
  * 第 1 行结果 held 为文本 "04"（经 INTEGER 亲和落库仍是 4）并带新备注：
    期望只更新 remark，held 的 UPDATE OF 通知不出现。
  * 第 2 行同时改成 available=3、held=7：期望单条 UPDATE 一次通过联合约束，
    只产生一条 held 通知，且通知里的 available=3（触发器看到整行最终状态）。
  * 无类型亲和列 misc 原存 INTEGER 1，结果给 REAL 1.0：期望真实存储类变为 real。
  * 第 4 行输出字典缺省 note 键：note 保持旧值；第 5 行显式返回 note=None：清空为 NULL。
  * 对照组：同一批数据不加 --only-changed，旧模式会因点了 held 列而给第 1 行补发通知。
  * 回滚组：追加一行后续行触发 CHECK 失败，命令非零退出；重开库核验前面的数据与
    触发器写入的持久通知记录全部停在提交之前（整批回滚）。

所有结论都通过重开数据库、查 sqlite_master 触发器定义、held_notice 真实记录和
typeof() 存储类型得出，不读取转换回调的返回值猜测写入。

运行：  .venv/bin/python verify_inventory_notify.py
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
WORKDIR = ROOT / ".verify_output"

SCHEMA_SQL = """
CREATE TABLE stock (
    id INTEGER PRIMARY KEY,
    available INTEGER NOT NULL,
    held INTEGER NOT NULL,
    remark TEXT,
    note TEXT,
    misc,
    payload TEXT,
    CHECK (available + held = 10)
);
CREATE TABLE held_notice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goods_id INTEGER NOT NULL,
    available INTEGER NOT NULL,
    held INTEGER NOT NULL,
    run_tag TEXT
);
CREATE TRIGGER stock_held_notify AFTER UPDATE OF held ON stock
BEGIN
    INSERT INTO held_notice (goods_id, available, held, run_tag)
    VALUES (NEW.id, NEW.available, NEW.held, 'delta');
END;
"""

SCENARIO_ROWS = [
    {
        "id": 1,
        "available": 6,
        "held": 4,
        "remark": "备注一号-旧",
        "note": None,
        "misc": None,
        "payload": json.dumps({"held": "04", "remark": "备注一号-新"}, ensure_ascii=False),
    },
    {
        "id": 2,
        "available": 6,
        "held": 4,
        "remark": "备注二号-旧",
        "note": None,
        "misc": None,
        "payload": json.dumps({"available": 3, "held": 7}),
    },
    {
        "id": 3,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": None,
        "misc": 1,
        "payload": json.dumps({"misc": 1.0}),
    },
    {
        "id": 4,
        "available": 6,
        "held": 4,
        "remark": "备注四号-改",
        "note": "备注四号-保留",
        "misc": None,
        "payload": json.dumps({"remark": "备注四号-改后"}),
    },
    {
        "id": 5,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": "备注五号-待清空",
        "misc": None,
        "payload": json.dumps({"note": None}),
    },
]

ROLLBACK_ROWS = SCENARIO_ROWS + [
    {
        "id": 6,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": None,
        "misc": None,
        "payload": json.dumps({"available": 9, "held": 9}),
    },
]

CHECKS = []


def check(name, condition, detail=""):
    CHECKS.append((name, bool(condition)))
    print("{} | {} {}".format("PASS" if condition else "FAIL", name, ("— " + detail) if detail else ""))
    return condition


def cli_command():
    exe = Path(sys.executable).parent
    script = exe / ("sqlite-transform" + (".exe" if os.name == "nt" else ""))
    if script.exists():
        return [str(script)]
    return [sys.executable, "-c", "from sqlite_transform.cli import cli; cli()"]


def build_db(path, rows):
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA_SQL)
    conn.executemany(
        "INSERT INTO stock (id, available, held, remark, note, misc, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                row["id"],
                row["available"],
                row["held"],
                row.get("remark"),
                row.get("note"),
                row.get("misc"),
                row["payload"],
            )
            for row in rows
        ],
    )
    conn.commit()
    conn.close()


def run_transform(db_path, only_changed):
    args = cli_command() + [
        "lambda",
        str(db_path),
        "stock",
        "payload",
        "--multi",
        "--silent",
        "--import",
        "json",
        "--code",
        "return json.loads(value)",
    ]
    if only_changed:
        args.append("--only-changed")
    return subprocess.run(args, capture_output=True, text=True)


def snapshot(conn):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT id, available, held, typeof(held), remark, note, "
            "typeof(note), misc, typeof(misc) FROM stock ORDER BY id"
        ).fetchall()
    ]


def print_evidence(conn, title):
    print("\n--- 证据: {} ---".format(title))
    triggers = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall()
    for name, sql in triggers:
        print("TRIGGER {}:\n  {}".format(name, " ".join(sql.split())))
    print("stock (id, available, held, typeof(held), remark, note, typeof(note), misc, typeof(misc)):")
    for row in conn.execute(
        "SELECT id, available, held, typeof(held), remark, note, "
        "typeof(note), misc, typeof(misc) FROM stock ORDER BY id"
    ):
        print("  ", tuple(row))
    print("held_notice records:")
    for row in conn.execute(
        "SELECT id, goods_id, available, held, run_tag FROM held_notice ORDER BY id"
    ):
        print("  ", tuple(row))
    print()


def phase_success():
    print("== 阶段 A：--only-changed 成功批次 ==")
    db_path = WORKDIR / "inventory_ok.db"
    build_db(db_path, SCENARIO_ROWS)

    proc = run_transform(db_path, only_changed=True)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    check("A0 CLI 退出码为 0", proc.returncode == 0, "rc={}".format(proc.returncode))

    conn = sqlite3.connect(str(db_path))
    try:
        row1 = conn.execute(
            "SELECT available, held, typeof(held), remark FROM stock WHERE id=1"
        ).fetchone()
        check(
            "A1 第1行 held 仍为 INTEGER 4（'04' 亲和归一同旧值）",
            tuple(row1) == (6, 4, "integer", "备注一号-新"),
            repr(tuple(row1)),
        )
        row2 = conn.execute(
            "SELECT available, held, typeof(held), remark FROM stock WHERE id=2"
        ).fetchone()
        check(
            "A2 第2行联合改为 3/7 且存储为 INTEGER",
            tuple(row2) == (3, 7, "integer", "备注二号-旧"),
            repr(tuple(row2)),
        )
        row3 = conn.execute(
            "SELECT misc, typeof(misc) FROM stock WHERE id=3"
        ).fetchone()
        check(
            "A3 无类型列 misc 由 INTEGER 1 变为 REAL 1.0（真实存储变化）",
            tuple(row3) == (1.0, "real"),
            repr(tuple(row3)),
        )
        row4 = conn.execute("SELECT remark, note FROM stock WHERE id=4").fetchone()
        check(
            "A4 缺去 note 输出键：remark 更新而 note 保持旧值",
            tuple(row4) == ("备注四号-改后", "备注四号-保留"),
            repr(tuple(row4)),
        )
        row5 = conn.execute("SELECT note, typeof(note) FROM stock WHERE id=5").fetchone()
        check(
            "A5 显式清空 note=None：落库为 SQL NULL（typeof=null）",
            tuple(row5) == (None, "null"),
            repr(tuple(row5)),
        )
        notices = [
            tuple(r)
            for r in conn.execute(
                "SELECT goods_id, available, held FROM held_notice ORDER BY id"
            ).fetchall()
        ]
        check(
            "A6 持久通知恰好一条：goods_id=2 且 available=3、held=7；第1行无 held 通知",
            notices == [(2, 3, 7)],
            repr(notices),
        )
        trigger_count = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name='stock_held_notify'"
        ).fetchone()[0]
        check("A7 真实 UPDATE OF held 触发器存在", trigger_count == 1)
        print_evidence(conn, "阶段 A 重开库核验")
    finally:
        conn.close()


def phase_legacy_control():
    print("== 阶段 B：不加 --only-changed 的旧模式对照 ==")
    db_path = WORKDIR / "inventory_legacy.db"
    build_db(db_path, SCENARIO_ROWS)

    proc = run_transform(db_path, only_changed=False)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    check("B0 旧模式 CLI 退出码为 0", proc.returncode == 0, "rc={}".format(proc.returncode))

    conn = sqlite3.connect(str(db_path))
    try:
        notices = [
            tuple(r)
            for r in conn.execute(
                "SELECT goods_id, available, held FROM held_notice ORDER BY id"
            ).fetchall()
        ]
        check(
            "B1 旧模式对第1行 '04' 同名同值 held 仍补发通知 (1,6,4)",
            (1, 6, 4) in notices,
            repr(notices),
        )
        check(
            "B2 旧模式第2行通知 (2,3,7) 照常产生",
            (2, 3, 7) in notices,
            repr(notices),
        )
        print_evidence(conn, "阶段 B 旧模式对照")
    finally:
        conn.close()


def phase_rollback():
    print("== 阶段 C：后续行约束失败 -> 整批回滚 ==")
    db_path = WORKDIR / "inventory_rollback.db"
    build_db(db_path, ROLLBACK_ROWS)

    setup = sqlite3.connect(str(db_path))
    before = snapshot(setup)
    setup.close()

    proc = run_transform(db_path, only_changed=True)
    combined = proc.stdout + proc.stderr
    check("C0 失败批次 CLI 非零退出", proc.returncode != 0, "rc={}".format(proc.returncode))
    check(
        "C1 错误信息指明 CHECK 约束失败并说明整批回滚",
        "CHECK constraint failed" in combined and "rolled back" in combined,
        combined.strip().splitlines()[-1] if combined.strip() else "",
    )

    conn = sqlite3.connect(str(db_path))  # 重开库，不依赖失败进程的连接
    try:
        after = snapshot(conn)
        check(
            "C2 重开库：前面 1-5 行（含存储类型）全部回到提交之前",
            after == before,
            "" if after == before else "before={!r}\nafter ={!r}".format(before, after),
        )
        notice_count = conn.execute("SELECT COUNT(*) FROM held_notice").fetchone()[0]
        check(
            "C3 重开库：触发器在失败批次中写入的持久通知记录全部回滚（0 条）",
            notice_count == 0,
            "count={}".format(notice_count),
        )
        print_evidence(conn, "阶段 C 失败重开库核验（应为初始状态、通知表为空）")
    finally:
        conn.close()


def main():
    if WORKDIR.exists():
        shutil.rmtree(WORKDIR)
    WORKDIR.mkdir(parents=True)
    print("Python:", sys.executable)
    print("CLI:", " ".join(cli_command()))
    print("核验产物目录:", WORKDIR)

    phase_success()
    phase_legacy_control()
    phase_rollback()

    failed = [name for name, ok in CHECKS if not ok]
    print("\n========================================")
    print("核验项 {} 个，失败 {} 个".format(len(CHECKS), len(failed)))
    if failed:
        print("失败项:")
        for name in failed:
            print("  -", name)
        return 1
    print("全部核验通过：增量模式只写真实变更列、同行单条 UPDATE、通知与存储类型符合预期、失败整批回滚。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
