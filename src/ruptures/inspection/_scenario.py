r"""巡检场景构造：现场三类设备配置、十六份双机尾段与性能验收样本。

本模块按来稿口径生成确定性的现场数据，供预览、签认对账与性能验收使用：

* :data:`DEVICE_CONFIGS`：现场既有的三类滑窗配置，窗口覆盖 32 至 128 个
  样本、采样检查步距 1 至 4、最短段 4 至 16 个样本；
* :func:`build_editions`：按本班原有配置组装数量版与报警版；
* :func:`build_tail_samples`：生成十六份完整双机尾段（每份二十次采样），
  其中两个班次组合的共同可能时刻互斥，复现题述分界无法在正式日报复现的
  情形；
* :func:`build_performance_streams`：两路各两万条已载入标量观测；
* :func:`measure_preview`：统计一次班次预览的耗时与新增峰值内存。
"""

from __future__ import annotations

import time
import tracemalloc
from typing import Optional

import numpy as np
from numpy.typing import NDArray

from ruptures.detection import Window

from ._core import (
    ALARM,
    QUANTITY,
    Observation,
    ReportEdition,
    TailSample,
)

DEVICE_CONFIGS: tuple[dict[str, int], ...] = (
    {"width": 32, "jump": 1, "min_size": 4},
    {"width": 64, "jump": 2, "min_size": 8},
    {"width": 128, "jump": 4, "min_size": 16},
)

N_TAIL_SAMPLES = 16
TAIL_LENGTH = 20
PERFORMANCE_N_SAMPLES = 20_000


def build_editions(
    n_bkps: int,
    pen: float,
    quantity_config: Optional[dict[str, int]] = None,
    alarm_config: Optional[dict[str, int]] = None,
) -> dict[str, ReportEdition]:
    """用本班原有检测配置组装两版日报。

    数量版沿用工单所签的分界数，报警版沿用整卷改变量经过当前惩罚门槛的
    出刊口径；两版各用各的配置，互不共用预览与签认。
    """
    quantity_config = quantity_config or DEVICE_CONFIGS[0]
    alarm_config = alarm_config or DEVICE_CONFIGS[1]
    return {
        QUANTITY: ReportEdition(
            edition=QUANTITY, n_bkps=n_bkps, **quantity_config
        ),
        ALARM: ReportEdition(edition=ALARM, pen=pen, **alarm_config),
    }


def _step_signal(
    n_samples: int,
    change_index: int,
    rng: np.random.Generator,
    shift: float = 6.0,
    noise_std: float = 0.2,
) -> NDArray[np.float64]:
    """带单一阶跃的标量信号，阶跃前后均值相差 ``shift``。"""
    signal = rng.normal(0.0, noise_std, size=n_samples)
    signal[change_index:] += shift
    return signal


def _to_observations(
    values: NDArray[np.float64],
    end_of_log_index: Optional[int] = None,
) -> tuple[Observation, ...]:
    observations = [
        Observation(value=float(value), timestamp=f"t-{index:04d}")
        for index, value in enumerate(values)
    ]
    if end_of_log_index is not None:
        marked = observations[end_of_log_index]
        observations[end_of_log_index] = Observation(
            value=marked.value,
            timestamp=marked.timestamp,
            end_of_log=True,
        )
    return tuple(observations)


def build_tail_samples(
    n_samples: int = 400,
    tail_length: int = TAIL_LENGTH,
    n_tail_samples: int = N_TAIL_SAMPLES,
    seed: int = 20261211,
    tail_returned: bool = True,
) -> dict[str, TailSample]:
    """生成十六份完整双机尾段来样。

    前八份（班次组合甲）两台设备的分界都落在 ``change_a``，后八份（班次
    组合乙）落在另一个下标 ``change_b``；两个物理时刻互斥，因此单份来样
    内的共同可能时刻跨来样取交集为空，题述那条已签分界无法在正式日报
    复现。每份尾段固定二十次采样，卷末样本带卷末标记。

    ``tail_returned=False`` 时构造的是尾段尚未回传的候选来样：尾段观测
    已随来稿登记但不计入可查来样，只能先发初步预览，待补登回传后再对账。
    """
    if n_samples <= tail_length:
        raise ValueError("整班长度必须长于尾段长度。")
    rng = np.random.default_rng(seed)
    change_a = n_samples // 2
    change_b = change_a + 40
    samples: dict[str, TailSample] = {}
    tail_start = n_samples - tail_length

    for order in range(n_tail_samples):
        sample_id = f"tail-{order:02d}"
        change_index = change_a if order < n_tail_samples // 2 else change_b
        device_ids = ("device-A", "device-B")
        prefixes: list[tuple[Observation, ...]] = []
        tails: list[tuple[Observation, ...]] = []
        for _ in device_ids:
            values = _step_signal(n_samples, change_index, rng)
            observations = _to_observations(
                values, end_of_log_index=n_samples - 1
            )
            prefixes.append(observations[:tail_start])
            tails.append(observations[tail_start:])
        samples[sample_id] = TailSample(
            sample_id=sample_id,
            device_ids=device_ids,
            prefix_observations=(prefixes[0], prefixes[1]),
            tail_observations=(tails[0], tails[1]),
            tail_starts=(tail_start, tail_start),
            tail_returned=tail_returned,
        )
    return samples


def build_performance_streams(
    n_samples: int = PERFORMANCE_N_SAMPLES,
    seed: int = 20261211,
) -> dict[str, NDArray[np.float64]]:
    """两路各两万条已载入的标量观测（平方损失口径）。"""
    rng = np.random.default_rng(seed)
    change_index = n_samples // 2
    return {
        "device-A": _step_signal(n_samples, change_index, rng),
        "device-B": _step_signal(n_samples, change_index, rng),
    }


def _make_estimator(
    signal: NDArray[np.float64],
    config: dict[str, int],
    n_bkps: Optional[int],
    pen: Optional[float],
) -> tuple[Window, list[int]]:
    if (n_bkps is None) == (pen is None):
        raise ValueError("数量版与报警版口径必须二选一。")
    estimator = Window(model="l2", **config).fit(signal)
    bkps = (
        estimator.predict(n_bkps=n_bkps)
        if n_bkps is not None
        else estimator.predict(pen=pen)
    )
    return estimator, bkps


def time_preview(
    signal: NDArray[np.float64],
    config: dict[str, int],
    n_bkps: Optional[int] = None,
    pen: Optional[float] = None,
) -> tuple[float, list[int]]:
    """计量一次滑窗预览的耗时（秒）与分界，不挂内存跟踪器。"""
    start = time.perf_counter()
    _, bkps = _make_estimator(signal, config, n_bkps, pen)
    return time.perf_counter() - start, bkps


def memory_peak_preview(
    signal: NDArray[np.float64],
    config: dict[str, int],
    n_bkps: Optional[int] = None,
    pen: Optional[float] = None,
) -> int:
    """单独计量一次预览触发的新增峰值内存（字节）。

    耗时与内存在两趟独立运行中测量，避免 :mod:`tracemalloc` 自身开销拖慢
    耗时口径。新增峰值内存只统计本次检测触发的 Python 分配。
    """
    tracemalloc.start()
    tracemalloc.reset_peak()
    _make_estimator(signal, config, n_bkps, pen)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak


def measure_preview(
    signal: NDArray[np.float64],
    config: dict[str, int],
    n_bkps: Optional[int] = None,
    pen: Optional[float] = None,
) -> tuple[float, int, list[int]]:
    """运行预览，返回 ``(耗时秒, 新增峰值字节, 分界)``。

    现场验收口径为 3 秒内可查、新增峰值内存不超过 128 MiB；内部按两趟
    独立运行分别计量耗时与内存。
    """
    elapsed, bkps = time_preview(signal, config, n_bkps=n_bkps, pen=pen)
    peak = memory_peak_preview(signal, config, n_bkps=n_bkps, pen=pen)
    return elapsed, peak, bkps
