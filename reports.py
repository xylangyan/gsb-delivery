"""Compatibility entry point (``reports`` / 报告) re-exporting Cangpan."""

from cangpan import *  # noqa: F401,F403
from cangpan import (  # noqa: F401
    ReportBook,
    ReopenedReport,
    Report,
    ReportEntry,
    ReportRegistry,
    ReportManager,
    CangpanSystem,
)

__all__ = [name for name in dir() if not name.startswith("_")]
