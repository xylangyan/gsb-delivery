#!/usr/bin/env python3
"""Root-level query entry point for the GSB1109 Thrift frame index.

The implementation lives in :mod:`thriftpy2.frameindex`; this shim keeps a
short, discoverable entry point at the repository root::

    python frame_index.py list --handoff fixtures/frame_collection/handoff.json
    python frame_index.py query --index fixtures/frame_collection/index.json \\
        --frame F0001

Library users can import the same API from ``thriftpy2.frameindex``.
"""

from thriftpy2.frameindex import (  # noqa: F401
    ByteRange,
    EvidenceRef,
    FrameIndex,
    FrameRecord,
    build_index,
    load_handoff,
    main,
    parse_wire_frame,
)

if __name__ == "__main__":
    raise SystemExit(main())
