"""Memory and time budget benchmark for windowed clock-segment re-checks.

The acceptance constraints for hundreds-of-MB volumes are:

* extra resident memory of a windowed re-check <= 96 MiB;
* re-checking one corrected clock segment (a few windows) takes <= 30 % of the
  time needed to re-read the whole volume.

Measurements run in fresh subprocesses so ``ru_maxrss`` reflects the
re-check path rather than a process that already built or read the volume.
"""

from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
WINDOW_RECORDS = 20_000
WINDOW_COUNT = 3
MEMORY_BUDGET_MIB = 96.0
TIME_RATIO_BUDGET = 0.30


def _rss_mib() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024.0


def build_big_volume(path: str | Path, n_records: int) -> Path:
    """Build a row-oriented uncompressed MDF with three float64 channels.

    Record stride is 24 bytes, so ``n_records`` records produce roughly
    ``24 * n_records`` bytes of data (8 M records ~= 192 MiB).  The REF clock
    restarts at the halfway record.
    """
    import numpy as np
    import mdfreader

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    half = n_records // 2
    ref = (np.arange(n_records, dtype=np.float64) % half)
    dut = ref + 0.01 * np.sin(np.arange(n_records, dtype=np.float64) / 7.0)
    signal = np.sin(np.arange(n_records, dtype=np.float64) / 101.0) * 100.0

    mdf = mdfreader.Mdf()
    mdf.add_channel("T_REF", ref, "T_REF", master_type=1, unit="s")
    mdf.add_channel("T_DUT", dut, "T_REF", unit="s")
    mdf.add_channel("T_SIG", signal, "T_REF", unit="V")
    started = time.perf_counter()
    mdf.write4(str(path), column_oriented=False, compression=False)
    return path


def _worker_full(path: str) -> dict[str, Any]:
    """Traditional whole-volume re-read + full clock comparison.

    Uses mdfreader to load the two clock channels for the entire volume and
    runs the same tolerance classification over every record, so the timing
    reflects the work a segment-correction re-check replaces.
    """
    import mdfreader

    started = time.perf_counter()
    mdf = mdfreader.Mdf(path, channel_list=["T_REF", "T_DUT"], metadata=2)
    ref = np_asarray(mdf.get_channel_data("T_REF"))
    dut = np_asarray(mdf.get_channel_data("T_DUT"))
    delta = dut - ref
    within = int((np_abs(delta) <= 1.0).sum())
    _ = float(ref[0]), float(dut[-1])
    elapsed = time.perf_counter() - started
    size = os.path.getsize(path)
    return {
        "mode": "full_volume_scan",
        "operation_seconds": round(elapsed, 6),
        "max_rss_mib": round(_rss_mib(), 2),
        "file_size_bytes": size,
        "records": int(len(ref)),
        "records_classified": int(len(delta)),
        "within_tolerance_points": within,
        "channels_loaded": ["T_REF", "T_DUT"],
    }


def np_asarray(value: Any) -> Any:
    import numpy as np

    if isinstance(value, np.ma.MaskedArray):
        return np.asarray(value.filled(0.0), dtype=np.float64)
    return np.asarray(value, dtype=np.float64)


def _worker_windowed(path: str) -> dict[str, Any]:
    from .mdf_window import WindowedMDF

    started = time.perf_counter()
    with WindowedMDF(path) as reader:
        group = reader.find_group("T_REF")
        n_records = int(group.record_count)
        half = n_records // 2
        windows = [
            (n_records // 10, n_records // 10 + WINDOW_RECORDS),
            (half + 200_000, half + 200_000 + WINDOW_RECORDS),
            (n_records - 300_000, n_records - 300_000 + WINDOW_RECORDS),
        ]
        records_read = 0
        classified = 0
        within = 0
        for i0, i1 in windows:
            i0 = max(0, min(i0, n_records))
            i1 = max(i0, min(i1, n_records))
            ref_values, _ = reader.read_channel_slice(group, "T_REF", i0, i1)
            dut_values, _ = reader.read_channel_slice(group, "T_DUT", i0, i1)
            delta = dut_values - ref_values
            within += int((np_abs(delta) <= 1.0).sum())
            classified += len(delta)
            records_read += i1 - i0
        elapsed = time.perf_counter() - started
        byte_span = group.record_file_span(
            max(0, windows[0][0]), min(n_records, windows[-1][1])
        )
    return {
        "mode": "windowed_segment_recheck",
        "operation_seconds": round(elapsed, 6),
        "max_rss_mib": round(_rss_mib(), 2),
        "records": n_records,
        "windows": [{"record_start": a, "record_end": b} for a, b in windows],
        "records_read": records_read,
        "records_classified": classified,
        "within_tolerance_points": within,
        "approx_window_byte_span": list(byte_span) if byte_span else None,
    }


def np_abs(values: Any) -> Any:
    import numpy as np

    return np.abs(values)


def _spawn_worker(worker: str, path: str) -> dict[str, Any]:
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKSPACE_ROOT) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    command = [
        sys.executable,
        "-m",
        "mdfreader.clockrecon.benchmark",
        "--worker",
        worker,
        "--path",
        path,
    ]
    proc = subprocess.run(
        command,
        cwd=str(WORKSPACE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"benchmark worker {worker} failed ({proc.returncode}): {proc.stderr[-2000:]}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"benchmark worker {worker} produced no JSON: stdout={proc.stdout[-1000:]} stderr={proc.stderr[-1000:]}")
    return json.loads(lines[-1])


def run_benchmark(
    *,
    path: str | None = None,
    n_records: int = 8_000_000,
    work_dir: str = "work/bench",
    build: bool = True,
) -> dict[str, Any]:
    work_path = Path(work_dir)
    if not work_path.is_absolute():
        work_path = WORKSPACE_ROOT / work_path
    volume = Path(path) if path else work_path / f"big_roll_{n_records}.mf4"
    if not volume.is_absolute():
        volume = WORKSPACE_ROOT / volume
    if build or not volume.exists():
        build_big_volume(volume, n_records)

    full = _spawn_worker("full", str(volume))
    windowed = _spawn_worker("windowed", str(volume))
    ratio = windowed["operation_seconds"] / max(full["operation_seconds"], 1e-9)
    memory_ok = windowed["max_rss_mib"] <= MEMORY_BUDGET_MIB
    time_ok = ratio <= TIME_RATIO_BUDGET
    return {
        "benchmark": "clock-reconcile budgets",
        "volume": str(volume),
        "file_size_mib": round(volume.stat().st_size / (1024 * 1024), 2),
        "n_records": n_records,
        "budget_memory_mib": MEMORY_BUDGET_MIB,
        "budget_time_ratio": TIME_RATIO_BUDGET,
        "full_volume_read": full,
        "windowed_recheck": windowed,
        "recheck_over_full_ratio": round(ratio, 4),
        "within_memory_budget": memory_ok,
        "within_time_budget": time_ok,
        "windows_per_segment": WINDOW_COUNT,
        "window_records_each": WINDOW_RECORDS,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="mdfreader.clockrecon.benchmark")
    parser.add_argument("--worker", choices=["full", "windowed"])
    parser.add_argument("--path")
    args = parser.parse_args(argv)
    if args.worker == "full":
        print(json.dumps(_worker_full(args.path), ensure_ascii=False))
        return 0
    if args.worker == "windowed":
        print(json.dumps(_worker_windowed(args.path), ensure_ascii=False))
        return 0
    report = run_benchmark()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["within_memory_budget"] and report["within_time_budget"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
