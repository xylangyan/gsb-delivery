r"""设备巡检日报：尾段来样、滑窗变点预览与签认台账。

本模块只依赖现场既有的平方损失口径（``CostL2``）与滑窗变点检测
（:class:`ruptures.detection.Window`），在其之上提供：

* :class:`Observation` / :class:`TailSample`：带物理时刻的观测与一份获准
  完整的双机尾段来样（含允许一起采用的尾段边界，卷末标记不计分界）；
* :class:`ReportEdition`：一种日报版本（数量版按工单分界数，报警版按整卷
  改变量与当前惩罚门槛）的检测配置与出刊口径；
* :class:`DeviceResult`：单台设备在单份来样上的滑窗结果，分界时间以新段
  首个样本随附的物理时刻为准；
* :class:`Preview`：预览凭证，记录来源、未签状态与公开范围，候选来样被
  排除后旧预览仍可重开；
* :class:`InspectionLedger`：值班签认台账，负责共同可能时刻的交集对账、
  已签项对所有获准来样的稳健性校验，以及正式日报复现。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Optional

import numpy as np
from numpy.typing import NDArray

from ruptures.costs import CostL2
from ruptures.detection import Window

QUANTITY = "quantity"
ALARM = "alarm"
EDITION_NAMES = (QUANTITY, ALARM)


@dataclass(frozen=True)
class Observation:
    """一条带物理时刻的标量观测。

    Args:
        value: 标量观测值（平方损失口径）。
        timestamp: 随样本附带的物理时刻；``None`` 表示该位置没有随附时刻，
            不能作为分界时间。
        end_of_log: 日志卷末标记。卷末标记不属于分界，仅用于说明尾段边界。
    """

    value: float
    timestamp: Optional[object] = None
    end_of_log: bool = False


@dataclass(frozen=True)
class TailSample:
    """一份获准完整来样的双机尾段。

    两台设备各给一段等长尾段（现场每份 20 次采样），``tail_start`` 给出
    允许一起采用的尾段起点（在整班观测中的下标）。尾段之外的已收观测通过
    ``prefix_observations`` 提供，两者拼接即为该来样对应的整班来样。

    Attributes:
        sample_id: 来样标识（现场共 16 份候选）。
        device_ids: 两台同版设备标识，顺序与 ``tail_observations`` 对齐。
        prefix_observations: 尾段之前各设备已收观测。
        tail_observations: 各设备获准一起采用的完整尾段观测。
        tail_starts: 各设备尾段起点在整班序列中的下标。
        excluded: 该候选来样是否已被排除；排除后不可再用于签认与出刊，但
            基于它生成的旧预览仍保留可查。
        tail_returned: 尾段是否已实际回传。为 ``False`` 时只允许基于已收
            前缀出预览，正式日报与签认必须等待尾段齐套。
    """

    sample_id: str
    device_ids: tuple[str, str]
    prefix_observations: tuple[tuple[Observation, ...], tuple[Observation, ...]]
    tail_observations: tuple[tuple[Observation, ...], tuple[Observation, ...]]
    tail_starts: tuple[int, int]
    excluded: bool = False
    tail_returned: bool = True

    def __post_init__(self) -> None:
        if len(self.device_ids) != 2:
            raise ValueError("一份尾段来样必须恰好包含两台设备。")
        tail_lengths = {len(seq) for seq in self.tail_observations}
        if len(tail_lengths) != 1:
            raise ValueError("两台设备的尾段采样次数必须一致。")
        for device_index in range(2):
            if len(self.prefix_observations[device_index]) != self.tail_starts[device_index]:
                raise ValueError("尾段起点必须与已收观测长度一致。")

    @property
    def tail_length(self) -> int:
        """每份尾段的采样次数。"""
        return len(self.tail_observations[0])

    @property
    def is_complete(self) -> bool:
        """是否为获准完整来样（未排除且尾段已回传）。"""
        return not self.excluded and self.tail_returned

    def observations(self, device_index: int) -> tuple[Observation, ...]:
        """重开该来样下指定设备当前可查的来样。

        尾段未回传时只返回已收前缀；尾段齐套后返回整班来样。
        """
        prefix = self.prefix_observations[device_index]
        if not self.tail_returned:
            return prefix
        return prefix + self.tail_observations[device_index]

    def signal(self, device_index: int) -> NDArray[np.float64]:
        """整班来样的标量信号，形状为 ``(n_samples,)``。"""
        observations = self.observations(device_index)
        return np.asarray([obs.value for obs in observations], dtype=np.float64)

    def boundary_timestamp(self, device_index: int, bkp_index: int) -> Optional[object]:
        """分界下标对应的物理时刻。

        分界时间以新段首个样本（下标 ``bkp_index``）随附的物理时刻为准；
        卷末标记位置（``end_of_log``）不属于分界，返回 ``None``。
        """
        observations = self.observations(device_index)
        target = observations[bkp_index]
        if target.end_of_log:
            return None
        return target.timestamp


@dataclass(frozen=True)
class ReportEdition:
    """一种日报版本的原有滑窗检测配置与出刊口径。

    两种日报继续按现行滑窗变点检测发版，各自使用本班提供的原有配置，
    各有自己的预览与签认。现场三类设备配置覆盖窗口宽度 32 至 128 个样本、
    采样检查步距 1 至 4、最短段 4 至 16 个样本。

    Args:
        edition: 版本名，``quantity``（数量版）或 ``alarm``（报警版）。
        width: 滑窗宽度（样本数）。
        jump: 采样检查步距。
        min_size: 最短段长度（样本数）。
        n_bkps: 数量版沿用工单所签的分界数；报警版必须为 ``None``。
        pen: 报警版整卷改变量需要跨过的当前惩罚门槛；数量版必须为
            ``None``。
    """

    edition: str
    width: int
    jump: int
    min_size: int
    n_bkps: Optional[int] = None
    pen: Optional[float] = None

    def __post_init__(self) -> None:
        if self.edition not in EDITION_NAMES:
            raise ValueError(f"未知日报版本：{self.edition!r}。")
        if self.edition == QUANTITY and self.n_bkps is None:
            raise ValueError("数量版必须沿用工单所签的分界数。")
        if self.edition == ALARM and self.pen is None:
            raise ValueError("报警版必须给出当前惩罚门槛。")
        if self.edition == QUANTITY and self.pen is not None:
            raise ValueError("数量版不使用惩罚门槛。")
        if self.edition == ALARM and self.n_bkps is not None:
            raise ValueError("报警版不使用工单反分界数。")
        if not 32 <= self.width <= 128:
            raise ValueError("窗口宽度必须覆盖 32 至 128 个样本。")
        if not 1 <= self.jump <= 4:
            raise ValueError("采样检查步距必须在 1 至 4 之间。")
        if not 4 <= self.min_size <= 16:
            raise ValueError("最短段必须覆盖 4 至 16 个样本。")

    def estimator(self) -> Window:
        """按原有配置实例化平方损失滑窗检测器。"""
        return Window(
            width=self.width,
            model="l2",
            jump=self.jump,
            min_size=self.min_size,
        )

    def predict(self, signal: NDArray[np.float64]) -> list[int]:
        """按本版口径出刊：数量版给定分界数，报警版走惩罚门槛。"""
        estimator = self.estimator().fit(signal)
        if self.edition == QUANTITY:
            return estimator.predict(n_bkps=self.n_bkps)
        return estimator.predict(pen=self.pen)


@dataclass(frozen=True)
class DeviceResult:
    """单台设备在单份获准来样、单个版本上的滑窗结果。

    Attributes:
        device_id: 设备标识。
        sample_id: 来样标识。
        edition: 日报版本。
        bkps: 滑窗输出的分界下标（含末位 ``n_samples``）。
        timestamps: 每个分界（不含末位）新段首个样本的物理时刻；卷末标记
            或缺失时刻对应 ``None``。
    """

    device_id: str
    sample_id: str
    edition: str
    bkps: tuple[int, ...]
    timestamps: tuple[Optional[object], ...]

    @property
    def change_timestamps(self) -> frozenset[object]:
        """可作为分界时间的物理时刻集合（不含卷末标记与缺失时刻）。"""
        return frozenset(ts for ts in self.timestamps if ts is not None)


@dataclass(frozen=True)
class Preview:
    """一版日报在一份来样上的预览凭证。

    预览在尾段数据尚未回传齐全时即可生成；它记录当时的来源、未签状态与
    公开范围。排除候选来样不会删除旧预览，只是把来源标记为已排除。

    Attributes:
        preview_id: 预览标识。
        edition: 日报版本，两版各有自己的预览与签认。
        sample_id: 生成预览所用的来样。
        device_results: 两台设备各自的检测结果。
        signed: 是否已签认。
        visibility: 公开范围标识（如班组、值班员范围）。
        source_excluded: 来源来样事后是否被排除。
        preliminary: 是否为尾段未回传齐套时发出的预览。初步预览只展示
            暂估重叠时刻，不显示共同可能，也不能签认。
        provisional_common_timestamps: 初步预览在已收前缀上算出的暂估
            重叠时刻，齐套后需重新对账。
    """

    preview_id: str
    edition: str
    sample_id: str
    device_results: tuple[DeviceResult, DeviceResult]
    signed: bool = False
    visibility: str = "shift"
    source_excluded: bool = False
    preliminary: bool = False
    provisional_common_timestamps: frozenset[object] = frozenset()

    @property
    def common_timestamps(self) -> frozenset[object]:
        """同一物理时刻在两台同版结果中同时出现，才显示为共同可能。

        尾段未回传齐套的初步预览不产生共同可能，只保留暂估重叠。
        """
        if self.preliminary:
            return frozenset()
        left, right = self.device_results
        return left.change_timestamps & right.change_timestamps


class InspectionLedger:
    """巡检预览、签认与正式日报的对账台账。

    台账持有本轮日报配置（两个版本）与全部候选尾段来样，负责：

    * 在指定来样上分别生成两版预览（各自独立）；
    * 计算共同可能时刻（仅限同一份获准完整来样内两台同版结果的交集）；
    * 校验已签项能否经得住每种获准来样；
    * 在补来实际样本后重开整班来样并复现正式日报。
    """

    def __init__(
        self,
        editions: dict[str, ReportEdition],
        samples: dict[str, TailSample],
    ) -> None:
        missing = set(EDITION_NAMES) - set(editions)
        if missing:
            raise ValueError(f"缺少日报版本配置：{sorted(missing)}。")
        if not samples:
            raise ValueError("至少需要一份候选尾段来样。")
        device_sets = {frozenset(sample.device_ids) for sample in samples.values()}
        if len(device_sets) != 1:
            raise ValueError("全部来样必须来自同一对设备。")
        self.editions = dict(editions)
        self.samples = dict(samples)
        self._previews: dict[str, Preview] = {}

    @property
    def previews(self) -> dict[str, Preview]:
        """全部预览凭证（含来源已被排除的旧预览）。"""
        return dict(self._previews)

    def allowed_samples(self) -> dict[str, TailSample]:
        """当前仍获准采用的来样（含尾段尚未回传的候选）。"""
        return {
            sample_id: sample
            for sample_id, sample in self.samples.items()
            if not sample.excluded
        }

    def complete_samples(self) -> dict[str, TailSample]:
        """尾段已回传齐套、可用于签认与正式日报的获准完整来样。"""
        return {
            sample_id: sample
            for sample_id, sample in self.samples.items()
            if sample.is_complete
        }

    def mark_tail_returned(self, sample_id: str) -> TailSample:
        """登记尾段已实际回传，候选来样转为完整来样。"""
        sample = self.samples[sample_id]
        if sample.excluded:
            raise ValueError(f"来样 {sample_id!r} 已排除，不能补登尾段。")
        updated = TailSample(
            sample_id=sample.sample_id,
            device_ids=sample.device_ids,
            prefix_observations=sample.prefix_observations,
            tail_observations=sample.tail_observations,
            tail_starts=sample.tail_starts,
            excluded=sample.excluded,
            tail_returned=True,
        )
        self.samples[sample_id] = updated
        return updated

    def exclude_sample(self, sample_id: str) -> None:
        """排除一份候选来样，并同步标记其旧预览的来源状态。

        旧预览仍然保留，可查到当时的来源、未签状态和公开范围。
        """
        sample = self.samples[sample_id]
        self.samples[sample_id] = TailSample(
            sample_id=sample.sample_id,
            device_ids=sample.device_ids,
            prefix_observations=sample.prefix_observations,
            tail_observations=sample.tail_observations,
            tail_starts=sample.tail_starts,
            excluded=True,
            tail_returned=sample.tail_returned,
        )
        for preview_id, preview in self._previews.items():
            if preview.sample_id == sample_id and not preview.source_excluded:
                self._previews[preview_id] = Preview(
                    preview_id=preview.preview_id,
                    edition=preview.edition,
                    sample_id=preview.sample_id,
                    device_results=preview.device_results,
                    signed=preview.signed,
                    visibility=preview.visibility,
                    source_excluded=True,
                    preliminary=preview.preliminary,
                    provisional_common_timestamps=preview.provisional_common_timestamps,
                )

    def run_device(
        self,
        edition_name: str,
        sample: TailSample,
        device_index: int,
    ) -> DeviceResult:
        """在单份来样的单台设备上运行指定版本的滑窗检测。"""
        edition = self.editions[edition_name]
        signal = sample.signal(device_index)
        bkps = [int(index) for index in edition.predict(signal)]
        timestamps = tuple(
            sample.boundary_timestamp(device_index, bkp_index)
            for bkp_index in bkps[:-1]
        )
        return DeviceResult(
            device_id=sample.device_ids[device_index],
            sample_id=sample.sample_id,
            edition=edition_name,
            bkps=tuple(bkps),
            timestamps=timestamps,
        )

    def make_preview(
        self,
        edition_name: str,
        sample_id: str,
        preview_id: Optional[str] = None,
        visibility: str = "shift",
    ) -> Preview:
        """基于一份来样生成某一版的预览（未签）。

        尾段尚未回传时也能出预览：该预览标记为初步预览，仅基于已收前缀
        给出暂估重叠时刻，不显示共同可能且不能签认；尾段齐套后重新生成
        的预览才参与共同可能对账。已被排除的来样不能再生成新预览。
        """
        sample = self.samples[sample_id]
        if sample.excluded:
            raise ValueError(f"来样 {sample_id!r} 已排除，不能再生成预览。")
        if preview_id is None:
            preview_id = f"{edition_name}-{sample_id}"
        if preview_id in self._previews:
            raise ValueError(f"预览标识已存在：{preview_id!r}。")
        results = tuple(
            self.run_device(edition_name, sample, device_index)
            for device_index in range(2)
        )
        preliminary = not sample.tail_returned
        provisional = (
            frozenset()
            if not preliminary
            else results[0].change_timestamps & results[1].change_timestamps
        )
        preview = Preview(
            preview_id=preview_id,
            edition=edition_name,
            sample_id=sample_id,
            device_results=results,
            signed=False,
            visibility=visibility,
            source_excluded=False,
            preliminary=preliminary,
            provisional_common_timestamps=provisional,
        )
        self._previews[preview_id] = preview
        return preview

    def common_possible_timestamps(
        self,
        edition_name: str,
        sample_id: str,
    ) -> frozenset[object]:
        """一份获准完整来样内两台同版结果同时出现的共同可能时刻。"""
        sample = self.samples[sample_id]
        if sample.excluded:
            raise ValueError(f"来样 {sample_id!r} 已排除，不能作为共同时刻来源。")
        if not sample.tail_returned:
            raise ValueError(f"来样 {sample_id!r} 尾段未回传，尚无共同可能时刻。")
        results = [
            self.run_device(edition_name, sample, device_index)
            for device_index in range(2)
        ]
        return results[0].change_timestamps & results[1].change_timestamps

    def cross_sample_common_timestamps(self, edition_name: str) -> frozenset[object]:
        """跨全部获准完整来样仍稳定成立的共同可能时刻。

        两份来自互斥班次组合的证据，其时刻交集不会在这里出现；同一物理
        时刻只有在每份获准完整来样的两台同版结果中同时出现才会保留。
        """
        complete = self.complete_samples()
        if not complete:
            return frozenset()
        per_sample = [
            self.common_possible_timestamps(edition_name, sample_id)
            for sample_id in complete
        ]
        return frozenset.intersection(*per_sample)

    def sign_preview(self, preview_id: str) -> Preview:
        """签认一份预览。

        已签项必须经得住每种获准完整来样：待签的共同可能时刻需要在所有
        完整来样的两台同版结果中同时出现；初步预览与来源被排除的旧预览
        都不能签认。
        """
        preview = self._previews[preview_id]
        if preview.source_excluded:
            raise ValueError("来源来样已被排除，该旧预览不能签认。")
        if preview.preliminary:
            raise ValueError("尾段尚未回传齐套，初步预览不能签认。")
        robust = self.cross_sample_common_timestamps(preview.edition)
        if not preview.common_timestamps.issubset(robust):
            raise ValueError(
                "待签共同时刻无法经得住每种获准来样，存在互斥班次组合证据。"
            )
        signed = Preview(
            preview_id=preview.preview_id,
            edition=preview.edition,
            sample_id=preview.sample_id,
            device_results=preview.device_results,
            signed=True,
            visibility=preview.visibility,
            source_excluded=preview.source_excluded,
            preliminary=preview.preliminary,
            provisional_common_timestamps=preview.provisional_common_timestamps,
        )
        self._previews[preview_id] = signed
        return signed

    def official_report(
        self,
        edition_name: str,
        sample_id: str,
    ) -> tuple[DeviceResult, DeviceResult]:
        """补来实际样本后重开整班来样，复现当天正式日报。"""
        sample = self.samples[sample_id]
        if sample.excluded:
            raise ValueError(f"来样 {sample_id!r} 已排除，不能用于正式日报。")
        if not sample.tail_returned:
            raise ValueError(f"来样 {sample_id!r} 尾段未回传，不能出正式日报。")
        return (
            self.run_device(edition_name, sample, 0),
            self.run_device(edition_name, sample, 1),
        )

    def reconcile(self, edition_name: str) -> dict[str, object]:
        """公开状态与正式日报对账。

        Returns:
            字典包含跨获准完整来样的稳健共同时刻、正式日报（取每份完整
            来样）的共同时刻，以及两者是否一致。
        """
        complete = self.complete_samples()
        robust = self.cross_sample_common_timestamps(edition_name)
        official = {
            sample_id: self.common_possible_timestamps(edition_name, sample_id)
            for sample_id in complete
        }
        consistent = all(timestamps == robust for timestamps in official.values())
        return {
            "robust_common_timestamps": robust,
            "official_common_timestamps": official,
            "consistent": consistent,
        }


def pairwise_mutually_exclusive(
    ledger: InspectionLedger,
    edition_name: str,
) -> frozenset[frozenset[str]]:
    """找出共同时刻互不相交的完整来样对（互斥班次组合证据）。"""
    complete = ledger.complete_samples()
    incompatible: set[frozenset[str]] = set()
    for left_id, right_id in combinations(sorted(complete), 2):
        left = ledger.common_possible_timestamps(edition_name, left_id)
        right = ledger.common_possible_timestamps(edition_name, right_id)
        if left.isdisjoint(right):
            incompatible.add(frozenset((left_id, right_id)))
    return frozenset(incompatible)


def l2_reconstruction_gain(
    signal: NDArray[np.float64],
    bkps: list[int],
) -> float:
    """整卷改变量：无分界与给定分界之间的平方损失下降量。

    报警版出刊口径要求该改变量经过当前惩罚门槛，本函数供口径核对使用。
    """
    cost = CostL2().fit(signal)
    n_samples = signal.shape[0]
    return cost.sum_of_costs([n_samples]) - cost.sum_of_costs(bkps)
