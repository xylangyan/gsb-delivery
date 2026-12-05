"""Singular-module compatibility shim for :mod:`snappy.members`.

The member-combined-volume API lives in :mod:`snappy.members`; this module
re-exports the same public surface for callers that import
``snappy.member``.
"""
from __future__ import absolute_import

from .members import (  # noqa: F401
    MEMBER_FORMATS,
    FrameRecord,
    MemberCursor,
    MemberError,
    MemberInterval,
    MemberLedger,
    MemberReader,
    MemberReceipt,
    VolumeSource,
    build_ledger,
    detect_member_format,
    extract_member,
    normalize_member_spec,
    open_member,
    read_member,
    read_members,
    MemberAutoReader,
    MemberResult,
    auto_read_member,
    member_auto_read,
    read_member_auto,
    decompress_member,
)
