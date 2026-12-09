"""Structured errors for ticket-driven garment composition.

Every failure that comes from a signed seam ticket carries enough provenance
to audit the original face and the conflicting geometry, and callers can keep
the last legal assembly on disk and reopen it.
"""


class GarmentError(Exception):
    """Base class for all garment composition errors."""


class TicketError(GarmentError):
    """A seam ticket is malformed, unresolvable, or inconsistent."""

    def __init__(self, message, ticket_id=None, details=None):
        super().__init__(message)
        self.ticket_id = ticket_id
        self.details = details or {}

    def to_dict(self):
        return {
            "type": self.__class__.__name__,
            "message": str(self),
            "ticket_id": self.ticket_id,
            "details": self.details,
        }


class TicketReferenceError(TicketError):
    """A ticket pair references a corner that does not exist in a piece."""


class TicketGeometryMismatchError(TicketError):
    """Ticketed corners do not land on the same transformed position."""


class SignatureError(GarmentError):
    """A signed transform failed signature verification."""


class DegenerateFaceError(TicketError):
    """A ticket merge would collapse a real source face.

    Attributes:
        original_face: Verifiable provenance of the face that degenerates
            (source file, face ordinal, line, corners and their coordinates).
        conflicting_geometry: The ticket group / pair that causes the collapse
            and the source locations of the conflicting corners.
    """

    def __init__(self, message, original_face=None, conflicting_geometry=None,
                 pair=None, ticket_id=None, details=None):
        details = dict(details or {})
        details.setdefault("original_face", original_face)
        details.setdefault("conflicting_geometry", conflicting_geometry)
        details.setdefault("pair", pair)
        super().__init__(message, ticket_id=ticket_id, details=details)
        self.original_face = original_face
        self.conflicting_geometry = conflicting_geometry
        self.pair = pair

    def to_dict(self):
        data = super().to_dict()
        data["original_face"] = self.original_face
        data["conflicting_geometry"] = self.conflicting_geometry
        data["pair"] = self.pair
        return data


class ArchiveError(GarmentError):
    """An archived garment could not be written or reopened."""


class ProjectError(GarmentError):
    """A garment project directory is missing or inconsistent."""
