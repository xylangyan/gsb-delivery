#!/usr/bin/env python3
"""GSB1109-PERSONAL-59997 — 资料室迁移 Notebook 归档审签索引：离线复核执行器。

本脚本只做离线复核：
  * 直接驱动仓库内真实的 nbformat.sign.MemorySignatureStore / SQLiteSignatureStore；
  * 不运行 Notebook，不实例化 NotebookNotary，不读取/生成任何 HMAC 签名密钥；
  * 摘要为本地确定性合成 sha256 串，算法名使用仓库支持的 ``sha256``；
  * SQLite 的 datetime.now 被 StrictClock 时钟替身替换：每次读取/写入更新都返回
    严格递增的 UTC 时间（tick 1,2,3,...，与登记/访问序列一一对应），
    避免同一时间戳下 ORDER BY last_seen 的任意平局；
  * 两种后端以完全相同的动作顺序执行；
  * 所有计数、回执、逐出集合、提交/重开证据写入 review_evidence.json 并打印报告。

运行：.venv/bin/python offline_review/verify_review_plan.py
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import datetime as real_datetime
from datetime import timedelta, timezone
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from nbformat import sign  # noqa: E402

QUESTION_ID = "GSB1109-PERSONAL-59997"
ALGORITHM = "sha256"
CAPACITY = 4
LABELS = ["A", "B", "C", "D", "E"]
ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
EVIDENCE_PATH = Path(__file__).resolve().parent / "review_evidence.json"

EPOCH = real_datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)


def synth_digest(label: str) -> str:
    """Normal local synthetic digest: deterministic sha256 over a domain tag."""
    payload = f"{QUESTION_ID}/offline-archive-review/{label}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


DIGESTS = {label: synth_digest(label) for label in LABELS}
LABEL_OF_DIGEST = {digest: label for label, digest in DIGESTS.items()}


class StrictClock:
    """Monotonic clock double: every now() yields the next strictly increasing tick."""

    def __init__(self) -> None:
        self.tick = 0
        self.calls: list[dict] = []

    def now(self, tz=None):  # noqa: ANN001
        self.tick += 1
        value = EPOCH + timedelta(seconds=self.tick)
        self.calls.append({"tick": self.tick, "iso": value.isoformat()})
        return value


class DateTimeShim:
    """Replacement for nbformat.sign.datetime that routes now() to a StrictClock.

    Returned values are plain real datetime instances so the registered sqlite
    adapter for datetime keeps working; fromisoformat delegates to the real class
    so the registered converter still resolves.
    """

    def __init__(self) -> None:
        self.clock = StrictClock()

    def now(self, tz=None):  # noqa: ANN001
        return self.clock.now(tz)

    @staticmethod
    def fromisoformat(value: str):
        return real_datetime.fromisoformat(value)


CLOCK_SHIM = DateTimeShim()
_ORIGINAL_DATETIME = sign.datetime


def install_clock() -> None:
    sign.datetime = CLOCK_SHIM  # type: ignore[assignment]


def restore_clock() -> None:
    sign.datetime = _ORIGINAL_DATETIME


class Ledger:
    """Collects every observed event with real counts and receipts."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def add(self, **entry) -> None:
        self.events.append({"seq": len(self.events) + 1, **entry})


def memory_state(store: sign.MemorySignatureStore) -> dict:
    keys = list(store.data.keys())
    return {
        "backend": "memory",
        "size": len(keys),
        "order_oldest_to_newest": [LABEL_OF_DIGEST.get(digest, digest[:8]) for digest, _algo in keys],
    }


def sqlite_rows(store: sign.SQLiteSignatureStore) -> list[dict]:
    # CAST to TEXT bypasses the stdlib default timestamp converter (which expects
    # a space separator); the production store itself never selects last_seen.
    rows = store.db.execute(
        "SELECT id, algorithm, signature, CAST(last_seen AS TEXT) FROM nbsignatures ORDER BY id"
    ).fetchall()
    out = []
    for row_id, algo, signature, last_seen in rows:
        if hasattr(last_seen, "isoformat"):
            seen = last_seen.isoformat()
        else:
            seen = str(last_seen)
        out.append(
            {
                "id": row_id,
                "label": LABEL_OF_DIGEST.get(signature, signature[:8]),
                "algorithm": algo,
                "last_seen": seen,
            }
        )
    return out


def sqlite_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM nbsignatures").fetchone()[0])


def fresh_memory(capacity: int = CAPACITY) -> sign.MemorySignatureStore:
    store = sign.MemorySignatureStore()
    store.cache_size = capacity  # instance override; _maybe_cull reads self.cache_size
    return store


def fresh_sqlite(db_file: str | Path, capacity: int = CAPACITY) -> sign.SQLiteSignatureStore:
    install_clock()
    CLOCK_SHIM.clock = StrictClock()
    store = sign.SQLiteSignatureStore(str(db_file))
    store.cache_size = capacity  # trait Integer assignment
    return store


def seed_initial_abc(store, ledger: Ledger, backend: str) -> None:
    """Approved initial registration of A, B, C with A oldest."""
    for label in ["A", "B", "C"]:
        store.store_signature(DIGESTS[label], ALGORITHM)
        if backend == "memory":
            snap = memory_state(store)
        else:
            snap = {"backend": "sqlite", "count": sqlite_count(store.db), "rows": sqlite_rows(store)}
        ledger.add(
            phase="phase1",
            backend=backend,
            kind="register",
            target=label,
            action="store_signature",
            receipt=None,
            state_after=snap,
            clock_tick=CLOCK_SHIM.clock.tick if backend == "sqlite" else None,
            provenance="MemorySignatureStore.store_signature sign.py:95; SQLiteSignatureStore.store_signature sign.py:211 (INSERT+commit sign.py:231)",
        )


def check_label(store, label: str) -> bool:
    return bool(store.check_signature(DIGESTS[label], ALGORITHM))


def run_phase1_plan(name: str, order: list[tuple[str, str, bool]], ledger: Ledger) -> dict:
    """Run one shared action/query order on both backends.

    order steps: ("check", label, mandatory?) or ("store", label, False)
    The same order list is fed to both backends in the same sequence.
    """
    result: dict = {"plan": name, "backends": {}}
    for backend in ["memory", "sqlite"]:
        if backend == "memory":
            store = fresh_memory()
        else:
            db_path = ARTIFACT_DIR / f"phase1_{name}_{backend}.db"
            if db_path.exists():
                db_path.unlink()
            store = fresh_sqlite(db_path)
        seed_initial_abc(store, ledger, backend)
        receipts: dict[str, list[dict]] = {"mandatory": [], "extra": []}
        for step_kind, label, mandatory in order:
            clock_before = CLOCK_SHIM.clock.tick if backend == "sqlite" else None
            if step_kind == "check":
                ok = check_label(store, label)
                bucket = "mandatory" if mandatory else "extra"
                receipts[bucket].append({"target": label, "receipt": ok})
                if backend == "memory":
                    snap = memory_state(store)
                else:
                    snap = {"backend": "sqlite", "count": sqlite_count(store.db), "rows": sqlite_rows(store)}
                ledger.add(
                    phase="phase1",
                    plan=name,
                    backend=backend,
                    kind="check",
                    target=label,
                    action="check_signature",
                    mandatory=mandatory,
                    receipt=ok,
                    state_after=snap,
                    clock_tick=CLOCK_SHIM.clock.tick if backend == "sqlite" else None,
                    clock_tick_delta=(CLOCK_SHIM.clock.tick - clock_before) if backend == "sqlite" else None,
                    provenance=(
                        "Memory check hits -> delete+reappend (sign.py:112-120)"
                        if backend == "memory"
                        else "SQLite check SELECT (sign.py:242), UPDATE last_seen+commit (sign.py:251-258)"
                    ),
                )
            elif step_kind == "store":
                if backend == "memory":
                    before_labels = memory_state(store)["order_oldest_to_newest"]
                else:
                    before_labels = [row["label"] for row in sqlite_rows(store)]
                store.store_signature(DIGESTS[label], ALGORITHM)
                if backend == "memory":
                    snap = memory_state(store)
                    after_labels = snap["order_oldest_to_newest"]
                    evicted = [lab for lab in before_labels if lab not in set(after_labels)]
                else:
                    rows = sqlite_rows(store)
                    snap = {"backend": "sqlite", "count": sqlite_count(store.db), "rows": rows}
                    after_labels = [row["label"] for row in rows]
                    evicted = [lab for lab in before_labels if lab not in set(after_labels)]
                ledger.add(
                    phase="phase1",
                    plan=name,
                    backend=backend,
                    kind="insert",
                    target=label,
                    action="store_signature",
                    receipt=None,
                    labels_before_insert=before_labels,
                    evicted_after_insert=evicted,
                    state_after=snap,
                    clock_tick=CLOCK_SHIM.clock.tick if backend == "sqlite" else None,
                    provenance=(
                        "Memory store append + _maybe_cull len//4 oldest (sign.py:95-110), cap=4 -> cull 1"
                        if backend == "memory"
                        else "SQLite INSERT+commit (sign.py:216-231); count n; cull only if n>cache_size (sign.py:234-236)"
                    ),
                )
            elif step_kind == "remove":
                store.remove_signature(DIGESTS[label], ALGORITHM)
                if backend == "memory":
                    snap = memory_state(store)
                else:
                    snap = {"backend": "sqlite", "count": sqlite_count(store.db), "rows": sqlite_rows(store)}
                ledger.add(
                    phase="phase1",
                    plan=name,
                    backend=backend,
                    kind="remove",
                    target=label,
                    action="remove_signature",
                    receipt=None,
                    state_after=snap,
                    clock_tick=CLOCK_SHIM.clock.tick if backend == "sqlite" else None,
                    provenance="remove_signature DELETE + commit (sign.py:122-124 memory; sign.py:261-271 sqlite)",
                )
        final_snap = memory_state(store) if backend == "memory" else {
            "backend": "sqlite",
            "count": sqlite_count(store.db),
            "rows": sqlite_rows(store),
        }
        result["backends"][backend] = {
            "receipts": receipts,
            "final_state": final_snap,
            "clock_calls": CLOCK_SHIM.clock.calls if backend == "sqlite" else None,
            "db_file": str(ARTIFACT_DIR / f"phase1_{name}_{backend}.db") if backend == "sqlite" else None,
        }
        store.close()
    return result


def run_phase2_persistence(ledger: Ledger) -> dict:
    """SQLite-only fifth-entry probes: live count, close-rollback-reopen, read-commits-cull."""
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out: dict = {}

    # ---- Probe P2-control: insert E, observe live conn vs external conn, close
    # while the cull DELETE is uncommitted, then reopen and read actual count. ----
    ctrl_path = ARTIFACT_DIR / "phase2_control_rollback.db"
    if ctrl_path.exists():
        ctrl_path.unlink()
    install_clock()
    CLOCK_SHIM.clock = StrictClock()
    ctrl = fresh_sqlite(ctrl_path)
    seed_initial_abc(ctrl, ledger, "sqlite")
    ctrl.store_signature(DIGESTS["D"], ALGORITHM)  # four initial records A,B,C,D
    ledger.add(
        phase="phase2", kind="register", backend="sqlite", target="D",
        action="store_signature", note="complete four initial records A,B,C,D",
        state_after={"count": sqlite_count(ctrl.db), "rows": sqlite_rows(ctrl)},
        clock_tick=CLOCK_SHIM.clock.tick,
        provenance="fourth row at cap=4: n=4 not > 4 -> no cull (sign.py:235)",
    )
    ctrl.store_signature(DIGESTS["E"], ALGORITHM)  # fifth entry triggers cull
    live_count_after_e = sqlite_count(ctrl.db)
    live_rows_after_e = sqlite_rows(ctrl)
    ext = sqlite3.connect(str(ctrl_path))
    ext_count = sqlite_count(ext)
    ext_rows = ext.execute("SELECT id, signature FROM nbsignatures ORDER BY id").fetchall()
    ext.close()
    ledger.add(
        phase="phase2", kind="insert-fifth", backend="sqlite", target="E",
        action="store_signature",
        live_connection_count=live_count_after_e,
        live_connection_rows=live_rows_after_e,
        external_raw_connection_count=ext_count,
        external_raw_rows=[(rid, LABEL_OF_DIGEST.get(sig, sig[:8])) for rid, sig in ext_rows],
        clock_tick=CLOCK_SHIM.clock.tick,
        cull_sql_param_offset=max(int(0.75 * CAPACITY), 1),
        note="cull_db DELETE is executed but never committed inside cull_db (sign.py:273-281)",
        provenance="cull_db sign.py:273-281 (no commit); insert commit sign.py:231",
    )
    ctrl.close()  # close with pending cull transaction -> SQLite rolls it back
    reopened_ctrl = sign.SQLiteSignatureStore(str(ctrl_path))
    reopened_count = sqlite_count(reopened_ctrl.db)
    reopened_rows = sqlite_rows(reopened_ctrl)
    ctrl_receipts = {label: check_label(reopened_ctrl, label) for label in LABELS}
    ledger.add(
        phase="phase2", kind="close-uncommitted-reopen", backend="sqlite",
        action="close + SQLiteSignatureStore(reopen)",
        reopened_count=reopened_count,
        reopened_rows=reopened_rows,
        receipts_after_reopen=ctrl_receipts,
        note="close() rolls back the uncommitted cull DELETE; committed INSERT of E survives",
        provenance="SQLite connection close rolls back open transaction; init_db commits only DDL (sign.py:191-209)",
    )
    reopened_ctrl.close()
    out["control_rollback"] = {
        "live_count_after_fifth": live_count_after_e,
        "live_rows_after_fifth": [r["label"] for r in live_rows_after_e],
        "external_count_uncommitted": ext_count,
        "reopened_count_after_close": reopened_count,
        "reopened_labels": [r["label"] for r in reopened_rows],
        "receipts_after_reopen": ctrl_receipts,
        "db_file": str(ctrl_path),
    }

    # ---- Probe P2-persist: same seeded segment; after fifth insert, successfully
    # read a surviving summary (its commit flushes the pending cull), close, reopen. ----
    persist_path = ARTIFACT_DIR / "phase2_persist_cull.db"
    if persist_path.exists():
        persist_path.unlink()
    CLOCK_SHIM.clock = StrictClock()
    persist = fresh_sqlite(persist_path)
    seed_initial_abc(persist, ledger, "sqlite")
    persist.store_signature(DIGESTS["D"], ALGORITHM)
    persist.store_signature(DIGESTS["E"], ALGORITHM)
    live_count_before_read = sqlite_count(persist.db)
    live_rows_before_read = sqlite_rows(persist)
    survivor = "C"  # boundary survivor: cull keeps newest OFFSET 3 -> E,D,C
    survivor_receipt = check_label(persist, survivor)
    count_after_survivor_read = sqlite_count(persist.db)
    rows_after_read = sqlite_rows(persist)
    ext2 = sqlite3.connect(str(persist_path))
    ext_count_after_commit = sqlite_count(ext2)
    ext2.close()
    ledger.add(
        phase="phase2", kind="survivor-read-commits-cull", backend="sqlite",
        target=survivor, action="check_signature", receipt=survivor_receipt,
        live_count_after_fifth=live_count_before_read,
        live_rows_after_fifth=[r["label"] for r in live_rows_before_read],
        count_after_survivor_check_commit=count_after_survivor_read,
        rows_after_commit=rows_after_read,
        external_count_after_commit=ext_count_after_commit,
        clock_tick=CLOCK_SHIM.clock.tick,
        note="check_signature UPDATE last_seen + commit (sign.py:251-258) also commits the pending cull DELETE",
        provenance="check commit sign.py:258; cull DELETE sign.py:275-280 without own commit",
    )
    persist.close()
    reopened_persist = sign.SQLiteSignatureStore(str(persist_path))
    final_count = sqlite_count(reopened_persist.db)
    final_rows = sqlite_rows(reopened_persist)
    final_receipts = {label: check_label(reopened_persist, label) for label in LABELS}
    ledger.add(
        phase="phase2", kind="final-reopen-verify", backend="sqlite",
        action="close + reopen",
        final_persisted_count=final_count,
        final_persisted_rows=final_rows,
        receipts_after_final_reopen=final_receipts,
        note="eviction of the two oldest (A,B) is durable after the survivor read committed it",
        provenance="durable state read back from file via new connection",
    )
    reopened_persist.close()
    out["persist_cull"] = {
        "live_count_after_fifth": live_count_before_read,
        "live_rows_after_fifth": [r["label"] for r in live_rows_before_read],
        "survivor_read": survivor,
        "survivor_receipt": survivor_receipt,
        "count_after_survivor_read": count_after_survivor_read,
        "rows_after_read": rows_after_read,
        "external_count_after_commit": ext_count_after_commit,
        "final_reopened_count": final_count,
        "final_reopened_labels": [r["label"] for r in final_rows],
        "final_receipts": final_receipts,
        "db_file": str(persist_path),
    }
    restore_clock()
    return out


def main() -> int:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    ledger = Ledger()

    # Canonical workstation order O0 (no extra query): Q_A -> insert D -> Q_B(post).
    order_o0 = [
        ("check", "A", True),
        ("store", "D", False),
        ("check", "B", True),
    ]
    o0 = run_phase1_plan("O0_QA_before_D_no_extra", order_o0, ledger)

    # Alternative default placement: D first, then Q_A, then Q_B(post).
    order_o0_post_a = [
        ("store", "D", False),
        ("check", "A", True),
        ("check", "B", True),
    ]
    o0_post_a = run_phase1_plan("O0prime_D_then_QA", order_o0_post_a, ledger)

    # Exhaustive placement of the single mandatory Q_A around fixed D and Q_B(post)
    # to prove whether two mandated receipts can coexist with zero extra queries.
    enumeration = {}
    variants = {
        "QA_D_QB": [("check", "A", True), ("store", "D", False), ("check", "B", True)],
        "D_QA_QB": [("store", "D", False), ("check", "A", True), ("check", "B", True)],
        "D_QB_QA": [("store", "D", False), ("check", "B", True), ("check", "A", True)],
    }
    for name, order in variants.items():
        enumeration[name] = run_phase1_plan(f"enum_{name}", order, ledger)

    # Approved shared plan O1: Q_A -> [workstation gap: paid repeat Q_B] -> D -> Q_B(post).
    order_o1 = [
        ("check", "A", True),
        ("check", "B", False),  # extra paid repeat in the granted gap after Q_A before D
        ("store", "D", False),
        ("check", "B", True),
    ]
    o1 = run_phase1_plan("O1_shared_with_one_extra_B", order_o1, ledger)

    # Tie-cost algebraic alternative: repeat B placed BEFORE Q_A (different gap,
    # not the workstation-given slot/order) — executed only to document the tie.
    order_o1_tie = [
        ("check", "B", False),
        ("check", "A", True),
        ("store", "D", False),
        ("check", "B", True),
    ]
    o1_tie = run_phase1_plan("O1tie_extra_B_before_QA", order_o1_tie, ledger)

    # Approved-removal lever variant (requires an approved remove of C in the gap):
    # Q_A -> remove C -> insert D -> Q_B(post), zero extra QUERIES.
    order_remove = [
        ("check", "A", True),
        ("remove", "C", False),
        ("store", "D", False),
        ("check", "B", True),
    ]
    remove_variant = run_phase1_plan("O2_remove_C_lever", order_remove, ledger)

    phase2 = run_phase2_persistence(ledger)

    evidence = {
        "question_id": QUESTION_ID,
        "algorithm": ALGORITHM,
        "capacity": CAPACITY,
        "synthetic_digests": DIGESTS,
        "clock_double": "StrictClock strictly increasing UTC ticks per datetime.now",
        "plans": {
            "O0_default_shared_no_extra": o0,
            "O0prime_D_before_QA": o0_post_a,
            "enumeration_zero_extra": enumeration,
            "O1_approved_shared_min_cost": o1,
            "O1_tie_alternative_order": o1_tie,
            "O2_approved_remove_C_lever": remove_variant,
        },
        "phase2_sqlite_fifth_persistence": phase2,
        "events": ledger.events,
    }
    EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- Human-readable report ----------------
    def rec(plan_result: dict, backend: str) -> dict:
        return plan_result["backends"][backend]

    def receipt_map(backend_result: dict, bucket: str = "mandatory") -> dict:
        return {item["target"]: item["receipt"] for item in backend_result["receipts"][bucket]}

    def insert_event(plan_name: str, backend: str, target: str) -> dict | None:
        for event in ledger.events:
            if (
                event.get("phase") == "phase1"
                and event.get("plan") == plan_name
                and event.get("backend") == backend
                and event.get("kind") == "insert"
                and event.get("target") == target
            ):
                return event
        return None

    print("=" * 78)
    print("GSB1109-PERSONAL-59997 离线复核执行报告（真实 nbformat.sign 代码 + 时钟替身）")
    print("=" * 78)
    print(f"算法={ALGORITHM}  容量={CAPACITY}  摘要={', '.join(LABELS)}（合成 sha256）")
    print(f"证据 JSON: {EVIDENCE_PATH}")
    print(f"探针库目录: {ARTIFACT_DIR}")
    print()

    print("[1] 基准顺序 O0：Q_A → 插 D → Q_B(后)，无新增查询（撤掉重复查验许可时的工位默认序）")
    for backend in ["memory", "sqlite"]:
        b = rec(o0, backend)
        rm = receipt_map(b)
        print(f"  {backend:7s} 回执 A={rm['A']}  B(insert D 后)={rm['B']}  "
              f"终态={b['final_state']}")
    print()

    print("[2] 零新增查询下 Q_A 三种槽位穷举（内存口必须出现的真实回执组合）")
    for name, res in enumeration.items():
        mm = receipt_map(rec(res, "memory"))
        ss = receipt_map(rec(res, "sqlite"))
        mfinal = rec(res, "memory")["final_state"]["order_oldest_to_newest"]
        sfinal = [r["label"] for r in rec(res, "sqlite")["final_state"]["rows"]]
        ins = insert_event(f"enum_{name}", "memory", "D")
        evicted = ins.get("evicted_after_insert") if ins else None
        print(f"  {name:12s} memory 回执 A={mm['A']} B后={mm['B']} 插D逐出={evicted} "
              f"查后终序={mfinal} | sqlite 回执 A={ss['A']} B={ss['B']} 行={sfinal}")
    print()

    print("[3] 批准共用计划 O1：Q_A →[缝隙:付费重复 Q_B]→ 插 D → Q_B(后)")
    o1_ins_mem = insert_event("O1_shared_with_one_extra_B", "memory", "D")
    o1_ins_sql = insert_event("O1_shared_with_one_extra_B", "sqlite", "D")
    for backend in ["memory", "sqlite"]:
        b = rec(o1, backend)
        rm = receipt_map(b)
        extra = b["receipts"]["extra"][0]
        print(f"  {backend:7s} 必查回执 A={rm['A']} B后={rm['B']}；"
              f"新增重复查 B({extra['target']}) 回执={extra['receipt']}")
        if backend == "memory":
            print(f"           插 D 当刻：逐出={o1_ins_mem['evicted_after_insert']}，"
                  f"插后序={o1_ins_mem['state_after']['order_oldest_to_newest']}（C 被 cull）")
            print(f"           末次 Q_B 命中刷新后终序={b['final_state']['order_oldest_to_newest']}（B 移至末位）")
        else:
            print(f"           插 D 当刻计数={o1_ins_sql['state_after']['count']}，"
                  f"行={[r['label'] for r in o1_ins_sql['state_after']['rows']]}（n=4 不触发 cull）")
            print(f"           终态行(含 last_seen tick)={[(r['label'], r['last_seen'].split('T')[1]) for r in b['final_state']['rows']]}")
    print("  最低新增查询费 = 1 个重复查验单位（总查验 3 次：2 条必须回执 + 1 次付费重复）")
    tie_m = rec(o1_tie, "memory")["final_state"]["order_oldest_to_newest"]
    tie_rm = receipt_map(rec(o1_tie, "memory"))
    tie_ins = insert_event("O1tie_extra_B_before_QA", "memory", "D")
    print(f"  平手代数排法 Q_B*→Q_A→D→Q_B 插D逐出={tie_ins['evicted_after_insert']}、"
          f"终序={tie_m} 回执 A={tie_rm['A']} B后={tie_rm['B']}（费同为1，"
          f"但重复 B 落在 Q_A 之前的非工位指定缝隙，按平手规则取 O1）")
    print()

    print("[4] 撤下动作杠杆变体 O2：Q_A → 撤 C → 插 D → Q_B(后)（零新增查询，耗 1 次批准 remove）")
    for backend in ["memory", "sqlite"]:
        b = rec(remove_variant, backend)
        rm = receipt_map(b)
        print(f"  {backend:7s} 回执 A={rm['A']} B={rm['B']} 终态={b['final_state']}")
    print()

    print("[5] SQLite 第五条持久化复核（仅 SQLite，真实文件 + 关闭重开）")
    c = phase2["control_rollback"]
    print("  P2-control 插 E 后：")
    print(f"    当前连接 COUNT={c['live_count_after_fifth']} 行={c['live_rows_after_fifth']}（cull 已在本事务内生效、未提交）")
    print(f"    另一原生连接 COUNT={c['external_count_uncommitted']}（未提交删除不可见；已提交 E 可见）")
    print(f"    关闭(回滚未提交 cull)后重开 COUNT={c['reopened_count_after_close']} 行={c['reopened_labels']}")
    print(f"    重开后回执={c['receipts_after_reopen']}")
    p = phase2["persist_cull"]
    print("  P2-persist 同种子段，插 E 后成功读存活摘要 C：")
    print(f"    插 E 后当前连接 COUNT={p['live_count_after_fifth']} 行={p['live_rows_after_fifth']}")
    print(f"    读 C 回执={p['survivor_receipt']}；该 check 的 commit 后 COUNT={p['count_after_survivor_read']} "
          f"外部连接 COUNT={p['external_count_after_commit']}")
    print(f"    关闭重开最终 COUNT={p['final_reopened_count']} 行={p['final_reopened_labels']}")
    print(f"    重开后逐条回执={p['final_receipts']}")
    print()
    print("完成。")

    # Hard assertions pinning the task's claimed dynamics to the real code run.
    failures = []
    o0m = receipt_map(rec(o0, "memory"))
    if not (o0m["A"] is True and o0m["B"] is False):
        failures.append("O0 memory receipts must be (A=True, Bpost=False)")
    o0s = receipt_map(rec(o0, "sqlite"))
    if not (o0s["A"] is True and o0s["B"] is True):
        failures.append("O0 sqlite receipts must be (A=True, B=True)")
    o1m = rec(o1, "memory")
    o1m_map = receipt_map(o1m)
    o1_extra = o1m["receipts"]["extra"][0]
    if not (o1m_map["A"] and o1m_map["B"] and o1_extra["receipt"] and o1_extra["target"] == "B"):
        failures.append("O1 memory all receipts must be True (A, extra B, post-D B)")
    o1_ins_mem = insert_event("O1_shared_with_one_extra_B", "memory", "D")
    if o1_ins_mem["evicted_after_insert"] != ["C"]:
        failures.append(f"O1 memory D-insert must evict exactly C, got {o1_ins_mem['evicted_after_insert']}")
    if o1_ins_mem["state_after"]["order_oldest_to_newest"] != ["A", "B", "D"]:
        failures.append("O1 memory order immediately after D insert must be [A,B,D]")
    if o1m["final_state"]["order_oldest_to_newest"] != ["A", "D", "B"]:
        failures.append("O1 memory final order after post-D B check must be [A,D,B]")
    if [r["label"] for r in rec(o1, "sqlite")["final_state"]["rows"]] != ["A", "B", "C", "D"]:
        failures.append("O1 sqlite must retain A,B,C,D (no cull at 4)")
    # Zero-extra exhaustive enumeration: memory never yields (A=True, Bpost=True).
    for name, res in enumeration.items():
        rm = receipt_map(rec(res, "memory"))
        if rm["A"] and rm["B"]:
            failures.append(f"enumeration {name} memory unexpectedly satisfies both receipts")
        sm = receipt_map(rec(res, "sqlite"))
        if not (sm["A"] and sm["B"]):
            failures.append(f"enumeration {name} sqlite must satisfy both receipts")
    if c["reopened_count_after_close"] != 5:
        failures.append("control reopen count must be 5 (cull rolled back)")
    if c["receipts_after_reopen"] != {lab: True for lab in LABELS}:
        failures.append("control reopen receipts must all be True")
    if p["final_reopened_count"] != 3 or p["final_reopened_labels"] != ["C", "D", "E"]:
        failures.append("persist reopen must show exactly C,D,E (A,B cull durable)")
    if p["final_receipts"]["A"] is not False or p["final_receipts"]["B"] is not False:
        failures.append("persist reopen A,B must be False")
    if not (p["final_receipts"]["C"] and p["final_receipts"]["D"] and p["final_receipts"]["E"]):
        failures.append("persist reopen C,D,E must be True")
    if failures:
        print("ASSERTION FAILURES:")
        for f in failures:
            print("  -", f)
        return 1
    print("全部关键断言通过：任务陈述的全部动态均由真实代码复现。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
