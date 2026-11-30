class DBFNotFound(IOError):
    """Raised if the DBF file was not found."""
    pass


class MissingMemoFile(IOError):
    """Raised if the corresponding memo file was not found."""


class RedactionError(IOError):
    """Raised when a redacted copy cannot be delivered safely.

    ``code`` is a short machine readable reason and ``report`` contains the
    same audit information that would have been written for a successful
    copy, including the cells and limits involved in the failure.
    """

    def __init__(self, message, code='unsafe', report=None):
        IOError.__init__(self, message)
        self.code = code
        self.report = report or {}


class ManifestError(RedactionError):
    """Raised for an invalid handover manifest."""

    def __init__(self, message, report=None):
        RedactionError.__init__(self, message, 'manifest', report)


class CertificateError(RedactionError):
    """Raised when an encoding certificate cannot be verified."""

    def __init__(self, message, report=None):
        RedactionError.__init__(self, message, 'encoding_certificate', report)


class LayoutError(RedactionError):
    """Raised when memos cannot be placed safely in the memo file."""

    def __init__(self, message, report=None):
        RedactionError.__init__(self, message, 'layout_infeasible', report)


class SignedRegionError(RedactionError):
    """Raised when the signed attachment region is invalid."""

    def __init__(self, message, report=None):
        RedactionError.__init__(self, message, 'signed_region', report)


class VerificationError(RedactionError):
    """Raised when the generated copy does not read back as planned."""

    def __init__(self, message, report=None):
        RedactionError.__init__(self, message, 'verification', report)


__all__ = ['DBFNotFound', 'MissingMemoFile', 'RedactionError',
           'ManifestError', 'CertificateError', 'LayoutError',
           'SignedRegionError', 'VerificationError']
