"""Pyzotero - Python wrapper for the Zotero API.

Maintainer note: this module defines the public API surface. When adding
a new public symbol, add it to both the imports below and to ``__all__``,
and update ``doc/index.rst`` if it is user-facing.
"""

import importlib.metadata

try:
    # __package__ allows for the case where __name__ is "__main__"
    __version__ = importlib.metadata.version(__package__ or __name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

# Public API exports
from pyzotero._bibtex import BibTeX
from pyzotero._client import Zotero
from pyzotero._search import SavedSearch
from pyzotero._upload import Zupload
from pyzotero._utils import chunks
from pyzotero.replenish import (
    BatchReceipt,
    EntryCheck,
    ReceiptEntry,
    ReceiptStore,
    ReplenishConflictError,
    ReplenishError,
    ReplenishOrder,
    ReplenishmentRunner,
    classify_attachment_response,
    conventional_filename,
    safe_component,
    sha256_file,
    verify_receipt,
)
from pyzotero.errors import (
    CallDoesNotExistError,
    ConflictError,
    CouldNotReachURLError,
    FileDoesNotExistError,
    HTTPError,
    InvalidItemFieldsError,
    LocalAPIDeniedError,
    LocalAPIKeyRequiredError,
    MissingCredentialsError,
    ParamNotPassedError,
    PreConditionFailedError,
    PreConditionRequiredError,
    PyZoteroError,
    RequestEntityTooLargeError,
    ResourceNotFoundError,
    ServerIDMismatchError,
    ServerIDRequiredError,
    TooManyItemsError,
    TooManyRequestsError,
    TooManyRetriesError,
    UnsupportedParamsError,
    UploadError,
    UserNotAuthorisedError,
)

__all__ = [
    "BatchReceipt",
    "BibTeX",
    "CallDoesNotExistError",
    "ConflictError",
    "CouldNotReachURLError",
    "EntryCheck",
    "FileDoesNotExistError",
    "HTTPError",
    "InvalidItemFieldsError",
    "LocalAPIDeniedError",
    "LocalAPIKeyRequiredError",
    "MissingCredentialsError",
    "ParamNotPassedError",
    "PreConditionFailedError",
    "PreConditionRequiredError",
    "PyZoteroError",
    "ReceiptEntry",
    "ReceiptStore",
    "ReplenishConflictError",
    "ReplenishError",
    "ReplenishOrder",
    "ReplenishmentRunner",
    "RequestEntityTooLargeError",
    "ResourceNotFoundError",
    "SavedSearch",
    "ServerIDMismatchError",
    "ServerIDRequiredError",
    "TooManyItemsError",
    "TooManyRequestsError",
    "TooManyRetriesError",
    "UnsupportedParamsError",
    "UploadError",
    "UserNotAuthorisedError",
    "Zotero",
    "Zupload",
    "__version__",
    "chunks",
    "classify_attachment_response",
    "conventional_filename",
    "safe_component",
    "sha256_file",
    "verify_receipt",
]
