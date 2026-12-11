# -*- coding: utf-8 -*-
"""Exceptions and conflict reporting for publishing."""

from .model import Conflict


class PublishError(Exception):
    """Raised when a publication cannot be committed without violating rules."""

    def __init__(self, message, conflicts=None):
        super(PublishError, self).__init__(message)
        self.conflicts = list(conflicts or [])

    def __str__(self):
        message = super(PublishError, self).__str__()
        details = []
        for conflict in self.conflicts:
            if hasattr(conflict, "as_dict"):
                item = conflict.as_dict()
            else:
                item = dict(conflict)
            where = []
            if item.get("collection"):
                where.append("collection=%s" % item["collection"])
            if item.get("reader"):
                where.append("reader=%s" % item["reader"])
            if item.get("concept"):
                where.append("concept=%s" % item["concept"])
            if item.get("key"):
                where.append("key=%r" % item["key"])
            details.append(
                "%s (%s)" % (item.get("code"), ", ".join(where) or "global")
            )
        if details:
            return "%s: %s" % (message, "; ".join(details))
        return message

    def as_dict(self):
        return {
            "error": str(self),
            "conflicts": [
                conflict.as_dict() if hasattr(conflict, "as_dict") else dict(conflict)
                for conflict in self.conflicts
            ],
        }


class PublishConflict(PublishError):
    """Raised when one or more concrete conflicts block a publication."""

    def __init__(self, conflicts, message=None):
        if message is None:
            message = "publication blocked by %d conflict(s)" % len(conflicts)
        super(PublishConflict, self).__init__(message, conflicts)


__all__ = ["PublishError", "PublishConflict", "Conflict"]
