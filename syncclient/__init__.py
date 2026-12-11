# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 The Radicale sync client authors
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""Collection-scoped sync client for Radicale sync-collection reports.

The client keeps one watermark (sync token) per collection, persists a
receipt for every request round, and only advances a watermark after the
whole response of that round has been applied atomically.
"""

from syncclient.client import (
    IncompleteResponseError,
    InvalidResponseError,
    RadicaleSyncClient,
)
from syncclient.model import (
    ChangeEntry,
    CollectionState,
    ItemRecord,
    SyncReceipt,
)
from syncclient.store import StateStore
from syncclient.transport import (
    RawResponse,
    ScriptedTransport,
    Transport,
    UrllibTransport,
)

__all__ = [
    "ChangeEntry",
    "CollectionState",
    "IncompleteResponseError",
    "InvalidResponseError",
    "ItemRecord",
    "RadicaleSyncClient",
    "RawResponse",
    "ScriptedTransport",
    "StateStore",
    "SyncReceipt",
    "Transport",
    "UrllibTransport",
]
