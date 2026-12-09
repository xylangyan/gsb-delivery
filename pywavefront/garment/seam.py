"""Seam ticket domain objects and signed corner references.

Convenience module exposing the ticket vocabulary of :mod:`pywavefront.garment`.
"""

from .model import (CornerRef, SeamPair, SeamRef, SeamTicket,
                    sign_payload, verify_signature, fingerprint, canonical_json)
from .errors import (TicketError, TicketReferenceError,
                     TicketGeometryMismatchError, DegenerateFaceError,
                     SignatureError)

__all__ = [
    "CornerRef", "SeamPair", "SeamRef", "SeamTicket",
    "sign_payload", "verify_signature", "fingerprint", "canonical_json",
    "TicketError", "TicketReferenceError", "TicketGeometryMismatchError",
    "DegenerateFaceError", "SignatureError",
]
