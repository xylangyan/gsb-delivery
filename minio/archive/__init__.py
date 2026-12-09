"""Offline, point-in-time catalogs over archived S3 packets.

This package is deliberately independent of any live object service.  Catalog
conclusions are reconstructed from original requests and responses, using the
bounded clock model of the machine that captured each packet.  See
:mod:`minio.archive.packet` for the packet format and
:mod:`minio.archive.catalog` for the consistency rules.
"""

from .archive import LocalArchive
from .catalog import Catalog, verify_catalog_document
from .clock import ClockModel, ClockRegistry, Interval
from .packet import Body, Evidence, parse_packet, verify_packet
from .signing import (
    SigningUnavailable,
    generate_keypair,
    public_key_of,
    verify_signatures,
)
from .store import EvidenceStore

__all__ = [
    "Body",
    "Catalog",
    "ClockModel",
    "ClockRegistry",
    "Evidence",
    "EvidenceStore",
    "Interval",
    "LocalArchive",
    "SigningUnavailable",
    "generate_keypair",
    "parse_packet",
    "public_key_of",
    "verify_catalog_document",
    "verify_packet",
    "verify_signatures",
]
