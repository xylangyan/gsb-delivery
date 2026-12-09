"""Compatibility entry point (``references`` / 公众引用) re-exporting Cangpan."""

from cangpan import *  # noqa: F401,F403
from cangpan import (  # noqa: F401
    ReferenceRegistry,
    ReferenceResolution,
    PublicReference,
    ReferenceState,
    ReferenceBook,
    PublicReferenceRegistry,
    CangpanSystem,
)

__all__ = [name for name in dir() if not name.startswith("_")]
