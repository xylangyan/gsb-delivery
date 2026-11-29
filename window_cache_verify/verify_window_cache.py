"""按坐标窗整形计算的 joblib 缓存前提核验.

故事映射:
  原块(分块)            -> run/store/<版本>/<块>.npy   硬盘上的原块
  路网(窗口 -> 分块)    -> run/store/<版本>/index.json v2 有一次更正(补边线标记)
  可补返回覆盖的读取接口 -> ChunkReader.coverage(): 读窗请求 -> 覆盖范围 + 内容哈希
  窗口整形计算          -> compute_window(): joblib Memory 缓存
  缓存键                -> (窗口, 覆盖范围+内容哈希); 版本号刻意不进键,
                           全部外部依赖经内容哈希抬进键里, 跨版本复用才成立.

调用方只持有: 分块版本号、查窗请求、读取接口; 不把整张栅格当显式参数复制进进程.

子命令:
  drive   建库 -> 起两个后台作业(v1/v2) -> 对账 -> 朴素键反例 -> 退休演示
  worker  后台作业: --version v1|v2 [--slow-last 秒]
  retire  退休清理: --version v1|v2  (只处理自己一侧的材料)
"""

import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from joblib import Memory

HERE = Path(__file__).resolve().parent
RUN = HERE / "run"
STORE = RUN / "store"
CACHE = RUN / "cache"         # 两版共用的结果缓存(复用发生在跨版本之间)
CACHE_NAIVE = RUN / "cache_naive"
REPORTS = RUN / "reports"
LOGS = RUN / "logs"
PUBLISHED = HERE / "published_results.json"

WINDOWS = ["w1", "w2", "w3"]

memory = Memory(str(CACHE), verbose=0)
memory_naive = Memory(str(CACHE_NAIVE), verbose=0)

# 进程级读取接口: 调用方只配置版本号, 不把栅格复制进每个进程
_READER = None


def configure(version):
    global _READER
    _READER = ChunkReader(version)


class ChunkReader:
    """读取接口: 按版本读硬盘上的原块; coverage() 补返回覆盖(范围+内容哈希)."""

    def __init__(self, version):
        self.dir = STORE / version
        self.index = json.loads((self.dir / "index.json").read_text())

    def read(self, chunk, slc):
        arr = np.load(self.dir / f"{chunk}.npy")
        start, stop = (int(x) for x in slc.split(":"))
        return np.ascontiguousarray(arr[start:stop])

    @staticmethod
    def _hash(arr):
        return hashlib.sha1(arr.tobytes() + str(arr.dtype).encode()).hexdigest()[:12]

    def coverage(self, window):
        cov = []
        for ent in self.index[window]:
            piece = self.read(ent["chunk"], ent["slice"])
            cov.append((ent["chunk"], ent["slice"], self._hash(piece)))
        return tuple(cov)


@memory.cache
def compute_window(window, coverage):
    """窗口整形计算. 键 = (窗口, 覆盖+内容哈希); 版本号不在键里."""
    pieces = [_READER.read(chunk, slc) for chunk, slc, _ in coverage]
    values = np.concatenate(pieces)
    return int(values.reshape(-1, 2).sum())  # 整形后求和


@memory_naive.cache
def compute_window_naive(window, recorded_chunks, recorded_hash):
    """反例: 只记录上回读过哪些块的明细(无当前覆盖), 判断能否复用."""
    pieces = [_READER.read(chunk, "0:4") for chunk in recorded_chunks]
    values = np.concatenate(pieces)
    return int(values.reshape(-1, 2).sum())


def build_store():
    (STORE / "v1").mkdir(parents=True, exist_ok=True)
    (STORE / "v2").mkdir(parents=True, exist_ok=True)
    # 新底稿保留旧 A 的数值
    np.save(STORE / "v1" / "A.npy", np.array([1, 2, 3, 4]))
    np.save(STORE / "v2" / "A.npy", np.array([1, 2, 3, 4]))
    # 改 B 中一处读数
    np.save(STORE / "v1" / "B.npy", np.array([10, 20, 30, 40]))
    np.save(STORE / "v2" / "B.npy", np.array([10, 20, 30, 99]))
    # 路网: v2 有一次更正, 把原来不在 A 的边线标记补齐 -> w1 覆盖到 B 的一小段
    idx1 = {"w1": [{"chunk": "A", "slice": "0:4"}],
            "w2": [{"chunk": "B", "slice": "0:4"}],
            "w3": [{"chunk": "A", "slice": "0:2"}]}
    idx2 = {"w1": [{"chunk": "A", "slice": "0:4"}, {"chunk": "B", "slice": "2:4"}],
            "w2": [{"chunk": "B", "slice": "0:4"}],
            "w3": [{"chunk": "A", "slice": "0:2"}]}
    (STORE / "v1" / "index.json").write_text(json.dumps(idx1))
    (STORE / "v2" / "index.json").write_text(json.dumps(idx2))


def log_event(version, msg):
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / f"{version}.log", "a") as fh:
        fh.write(json.dumps({"t": time.time(), "v": version, "msg": msg}) + "\n")


def cmd_worker(version, slow_last):
    configure(version)
    reader = _READER
    log_event(version, f"确认路网结果 {reader.index}")
    report = {"version": version, "windows": {}}
    for pos, window in enumerate(WINDOWS):
        cov = reader.coverage(window)           # 读接口补返回覆盖
        used_cache = compute_window.check_call_in_cache(window, cov)
        result = compute_window(window, cov)
        report["windows"][window] = {
            "adopted_sources": [f"{c}[{s}]#{h}" for c, s, h in cov],
            "used_cache": used_cache,
            "result": result,
        }
        log_event(version, f"{window} {'用旧缓存' if used_cache else '重新计算'} -> {result}")
        if pos == len(WINDOWS) - 1 and slow_last:
            log_event(version, f"最后一窗已算完, 写报告前再处理 {slow_last}s")
            time.sleep(slow_last)               # 第一版最后一个进程尚未写完
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"{version}_report.json").write_text(json.dumps(report, indent=2))
    log_event(version, "报告写完")


def cmd_retire(version):
    for path in (REPORTS / f"{version}_report.json", LOGS / f"{version}.log"):
        if path.exists():
            path.unlink()
    print(f"[退休] {version} 一侧只清掉自己的报告与日志")


def cmd_drive():
    if RUN.exists():
        shutil.rmtree(RUN)
    build_store()
    print("== 依赖范围(路网 -> 原块) ==")
    for version in ("v1", "v2"):
        reader = ChunkReader(version)
        for window in WINDOWS:
            print(f"  {version} {window}: {[f'{c}[{s}]' for c, s, _ in reader.coverage(window)]}")

    print("\n== 起两个后台作业: v1(末窗写完前拖 2s) 与 v2 ==")
    py = sys.executable
    p_old = subprocess.Popen([py, __file__, "worker", "--version", "v1", "--slow-last", "2"])
    time.sleep(0.4)
    p_new = subprocess.Popen([py, __file__, "worker", "--version", "v2"])
    p_old.wait()
    p_new.wait()

    events = []
    for version in ("v1", "v2"):
        for line in (LOGS / f"{version}.log").read_text().splitlines():
            events.append(json.loads(line))
    t0 = min(e["t"] for e in events)
    print("\n== 并发时间线 ==")
    for e in sorted(events, key=lambda e: e["t"]):
        print(f"  +{e['t'] - t0:5.2f}s [{e['v']}] {e['msg']}")
    t_new_confirm = min(e["t"] for e in events if e["v"] == "v2" and "确认路网" in e["msg"])
    t_old_done = max(e["t"] for e in events if e["v"] == "v1")
    assert t_new_confirm < t_old_done, "新版应在旧版末进程写完前确认路网"
    print(f"  -> 新版确认路网(+{t_new_confirm - t0:.2f}s) 早于 旧版末进程写完(+{t_old_done - t0:.2f}s)")

    published = json.loads(PUBLISHED.read_text())
    print("\n== 对账: 后台作业读回的结果 vs 已公开两版结果 ==")
    ok = True
    for version in ("v1", "v2"):
        report = json.loads((REPORTS / f"{version}_report.json").read_text())
        for window in WINDOWS:
            w = report["windows"][window]
            expect = published[version][window]
            mark = "OK" if w["result"] == expect else "不符"
            ok &= w["result"] == expect
            print(f"  {version} {window}: 结果={w['result']:>4} 公开={expect:>4} {mark} "
                  f"用旧缓存={w['used_cache']} 源窗={w['adopted_sources']}")
    assert ok

    print("\n== 复用与重新计算分别发生在哪里 ==")
    r2 = json.loads((REPORTS / "v2_report.json").read_text())
    for window in WINDOWS:
        used = r2["windows"][window]["used_cache"]
        why = {"w1": "覆盖更正: 新增 B[2:4], 键变", "w2": "B 中一处读数被改, 哈希变",
               "w3": "覆盖与 A 内容都没变, 键同 v1"}[window]
        print(f"  v2 {window}: {'复用旧缓存' if used else '重新计算'}  ({why})")
    assert r2["windows"]["w1"]["used_cache"] is False
    assert r2["windows"]["w2"]["used_cache"] is False
    assert r2["windows"]["w3"]["used_cache"] is True

    print("\n== 缓存前提核对: 只记录上回明细的朴素键 ==")
    configure("v1")
    cov_v1 = _READER.coverage("w1")
    recorded = tuple(c for c, _, _ in cov_v1)            # 上回只从 A 读过
    h_v1 = hashlib.sha1(np.concatenate([_READER.read(c, "0:4") for c in recorded]).tobytes()).hexdigest()[:12]
    naive_v1 = compute_window_naive("w1", recorded, h_v1)
    configure("v2")
    h_v2 = hashlib.sha1(np.concatenate([_READER.read(c, "0:4") for c in recorded]).tobytes()).hexdigest()[:12]
    naive_hit = compute_window_naive.check_call_in_cache("w1", recorded, h_v2)
    naive_v2 = compute_window_naive("w1", recorded, h_v2)
    print(f"  朴素键: 记录明细={recorded}, v1 结果={naive_v1}, v2 命中旧缓存={naive_hit} -> {naive_v2}")
    print(f"  正确键: v2 w1 应重算 -> {r2['windows']['w1']['result']} (公开 {published['v2']['w1']})")
    assert naive_hit and naive_v2 != published["v2"]["w1"], "朴素键会误判复用, 前提不成立"
    assert r2["windows"]["w1"]["result"] == published["v2"]["w1"], "覆盖+哈希进键则前提成立"
    print("  -> 前提核对: 只记明细会误判复用; 把当前覆盖+内容哈希抬进键才成立")

    print("\n== 退休: v1 一侧退场 ==")
    cmd_retire("v1")
    left = sorted(str(p.relative_to(RUN)) for p in RUN.rglob("*") if p.is_file())
    print("  剩余材料:", [p for p in left if not p.startswith("cache")])
    print(f"  共享缓存仍在: cache/ 与 cache_naive/ 共 {sum(1 for p in left if p.startswith('cache'))} 个文件")
    configure("v2")
    cov = _READER.coverage("w3")
    print(f"  v1 退休后 v2 w3 仍可命中共享缓存: {compute_window.check_call_in_cache('w3', cov)}")
    print("\n全部核验通过")


if __name__ == "__main__":
    args = sys.argv[1:]
    cmd = args[0]
    if cmd == "drive":
        cmd_drive()
    elif cmd == "worker":
        cmd_worker(args[args.index("--version") + 1],
                   float(args[args.index("--slow-last") + 1]) if "--slow-last" in args else 0)
    elif cmd == "retire":
        cmd_retire(args[args.index("--version") + 1])
