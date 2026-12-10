r"""设备巡检日报：尾段来样预览、签认台账与正式日报对账。"""

from ._core import (
    ALARM,
    QUANTITY,
    DeviceResult,
    InspectionLedger,
    Observation,
    Preview,
    ReportEdition,
    TailSample,
    l2_reconstruction_gain,
    pairwise_mutually_exclusive,
)
from ._scenario import (
    DEVICE_CONFIGS,
    N_TAIL_SAMPLES,
    PERFORMANCE_N_SAMPLES,
    TAIL_LENGTH,
    build_editions,
    build_performance_streams,
    build_tail_samples,
    measure_preview,
    memory_peak_preview,
    time_preview,
)

__all__ = [
    "ALARM",
    "QUANTITY",
    "DEVICE_CONFIGS",
    "N_TAIL_SAMPLES",
    "PERFORMANCE_N_SAMPLES",
    "TAIL_LENGTH",
    "DeviceResult",
    "InspectionLedger",
    "Observation",
    "Preview",
    "ReportEdition",
    "TailSample",
    "build_editions",
    "build_performance_streams",
    "build_tail_samples",
    "l2_reconstruction_gain",
    "measure_preview",
    "memory_peak_preview",
    "pairwise_mutually_exclusive",
    "time_preview",
]
