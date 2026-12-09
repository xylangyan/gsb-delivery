"""Compatibility entry point (``paths``) re-exporting the path core."""

from cangpan import *  # noqa: F401,F403
from cangpan.paths import (  # noqa: F401
    PathRef,
    parse_path,
    resolve,
    read,
    get,
    path_exists,
    source_identity,
    describe_query,
    DOTTED,
    LIST,
    LITERAL,
    SEGMENTS,
)

__all__ = [name for name in dir() if not name.startswith("_")]
