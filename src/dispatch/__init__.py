"""Inter-library exchange dispatch with pyluach-backed ritual checks.

Public entry point: :func:`dispatch.pipeline.build_pipeline`.
"""

from .ledger import MaterialLedger, load_ledger
from .pipeline import build_pipeline, write_artifacts

__all__ = ["MaterialLedger", "load_ledger", "build_pipeline", "write_artifacts"]
__version__ = "1.0.0"
