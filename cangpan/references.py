"""Public references bound to stable object identity.

A public citation published by a page is bound to the object identity that was
approved at publication time.  Moving the object (even across tables) does not
break the binding: resolution follows the identity to its current position.
The reference becomes invalid only when the referenced object's deletion is
approved or when the reference itself is revoked.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .errors import UnknownReferenceError
from .model import ObjectRecord, PublicReference, ReferenceState


@dataclass
class ReferenceResolution:
    reference: PublicReference
    valid: bool
    reason: Optional[str]
    object: Optional[ObjectRecord]
    location: Optional[Dict[str, Any]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reference": self.reference.to_dict(),
            "valid": self.valid,
            "reason": self.reason,
            "object_id": self.object.object_id if self.object else None,
            "location": self.location,
        }


class ReferenceRegistry:
    """Registry of page-published public references."""

    def __init__(self, system: Any = None, clock: Any = time.time):
        self._system = system
        self._clock = clock
        self._refs: Dict[str, PublicReference] = {}
        self._counter = 0

    def bind(self, system: Any) -> None:
        self._system = system

    def _new_id(self, prefix: str = "REF") -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:04d}"

    # -- publishing -------------------------------------------------------

    def publish(
        self,
        page: str,
        object_id: str,
        *,
        reference_id: Optional[str] = None,
        publisher: Optional[str] = None,
        note: str = "",
        approved: bool = True,
    ) -> PublicReference:
        if self._system is None:
            raise RuntimeError("ReferenceRegistry is not bound to a CangpanSystem")
        obj = self._system.get_object(object_id)
        if not approved:
            raise ValueError("public reference requires an approved stable object identity")

        ref_id = reference_id or self._new_id()
        if ref_id in self._refs:
            raise ValueError(f"reference id {ref_id!r} already exists")

        reference = PublicReference(
            reference_id=ref_id,
            page=str(page),
            object_id=obj.object_id,
            status=ReferenceState.ACTIVE.value,
            publisher=publisher,
            note=note,
            created_version=self._system.catalog.version,
            created_at=self._clock(),
        )
        self._refs[ref_id] = reference
        self._system.ledger.record_event(
            "reference_published",
            obj.object_id,
            version=reference.created_version,
            detail={"reference_id": ref_id, "page": reference.page, "publisher": publisher},
        )
        return reference

    # -- queries ----------------------------------------------------------

    def get(self, reference_id: str) -> PublicReference:
        try:
            return self._refs[reference_id]
        except KeyError:
            raise UnknownReferenceError(f"unknown public reference: {reference_id!r}") from None

    def all(self) -> List[PublicReference]:
        return list(self._refs.values())

    def for_page(self, page: str) -> List[PublicReference]:
        return [ref for ref in self._refs.values() if ref.page == str(page)]

    def for_object(self, object_id: str) -> List[PublicReference]:
        return [ref for ref in self._refs.values() if ref.object_id == object_id]

    def active_for_object(self, object_id: str) -> List[PublicReference]:
        return [ref for ref in self.for_object(object_id) if ref.is_live]

    def is_valid(self, reference_id: str) -> bool:
        return self.resolve(reference_id).valid

    # -- lifecycle --------------------------------------------------------

    def revoke(self, reference_id: str, *, reason: Optional[str] = None) -> PublicReference:
        reference = self.get(reference_id)
        if reference.status == ReferenceState.REVOKED.value:
            return reference
        reference.status = ReferenceState.REVOKED.value
        reference.revoked_at = self._clock()
        reference.reason = reason or "reference_revoked"
        if self._system is not None:
            self._system.ledger.record_event(
                "reference_revoked",
                reference.object_id,
                version=self._system.catalog.version,
                detail={"reference_id": reference.reference_id, "reason": reference.reason},
            )
        return reference

    def invalidate_for_object(
        self,
        object_id: str,
        *,
        reason: str = "object_deleted",
    ) -> List[PublicReference]:
        """Invalidate every live reference bound to a deleted object."""
        invalidated: List[PublicReference] = []
        now = self._clock()
        for reference in self.for_object(object_id):
            if reference.status == ReferenceState.ACTIVE.value:
                reference.status = ReferenceState.INVALID.value
                reference.invalidated_at = now
                reference.reason = reason
                invalidated.append(reference)
                if self._system is not None:
                    self._system.ledger.record_event(
                        "reference_invalidated",
                        object_id,
                        version=self._system.catalog.version,
                        detail={"reference_id": reference.reference_id, "reason": reason},
                    )
        return invalidated

    # -- resolution -------------------------------------------------------

    def resolve(self, reference_id: str) -> ReferenceResolution:
        reference = self.get(reference_id)
        obj: Optional[ObjectRecord] = None
        reason: Optional[str] = None
        valid = True

        if reference.status == ReferenceState.REVOKED.value:
            valid = False
            reason = reference.reason or "reference_revoked"
        elif reference.status == ReferenceState.INVALID.value:
            valid = False
            reason = reference.reason or "reference_invalidated"
        elif self._system is not None:
            try:
                obj = self._system.get_object(reference.object_id)
            except Exception:
                obj = None
                valid = False
                reason = "object_identity_unknown"
            else:
                if not obj.is_active:
                    valid = False
                    reason = "object_deleted"

        location = obj.location.to_dict() if obj is not None and obj.location else None
        if valid and obj is not None:
            reference.resolved_object_id = obj.object_id
        return ReferenceResolution(
            reference=reference,
            valid=valid,
            reason=reason,
            object=obj,
            location=location,
        )

    def resolve_object(self, reference_id: str) -> ObjectRecord:
        resolution = self.resolve(reference_id)
        if not resolution.valid or resolution.object is None:
            from .errors import ReferenceInvalidError

            raise ReferenceInvalidError(
                f"reference {reference_id!r} is not valid: {resolution.reason}"
            )
        return resolution.object

    def resolve_value(self, reference_id: str) -> Dict[str, Any]:
        """Resolve a reference to the current positional document value."""
        obj = self.resolve_object(reference_id)
        if self._system is not None and obj.location is not None:
            try:
                return self._system.catalog.read(
                    obj.location.table,
                    obj.location.path_ref(),
                )
            except KeyError:
                return obj.display_document()
        return obj.display_document()

    def to_dict(self) -> Dict[str, Any]:
        return {"references": [ref.to_dict() for ref in self.all()]}

    # -- verb aliases -----------------------------------------------------

    add = publish
    register = publish
    create = publish
    add_reference = publish
    publish_public_reference = publish
    revoke_reference = revoke
    cancel = revoke
    resolve_ref = resolve
    get_reference = get
    list_references = all
    references_for_page = for_page
    references_for_object = for_object
