from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Text

from pypinyin.permission.store import PermissionStore
from pypinyin.permission.store import ReadingPermission
from pypinyin.permission.store import _Node

STYLE_TONE: Text
STYLE_TONE2: Text


class PermissionVersion(object):
    store: PermissionStore
    root: _Node
    name: Optional[Text]

    def __init__(self, store: Optional[PermissionStore] = ...,
                 root: Optional[_Node] = ...,
                 name: Optional[Text] = ...) -> None: ...

    def get(self, segment: Text, index: int
            ) -> Optional[List[Text]]: ...

    def source(self, segment: Text, index: int
               ) -> Optional[Text]: ...

    def permission(self, segment: Text,
                   index: int) -> Optional[ReadingPermission]: ...

    def contains(self, segment: Text) -> bool: ...

    def segments(self) -> List[Text]: ...

    def is_phrase_permission(self, segment: Text) -> bool: ...

    def grant(self, segment: Text, readings: Dict[int, Any],
              sources: Optional[Dict[int, Text]] = ...,
              style: Text = ...) -> PermissionVersion: ...

    def revoke(self, segment: Text) -> PermissionVersion: ...

    def diff(self, other: PermissionVersion) -> Set[Text]: ...

    def save(self, path: Text) -> None: ...

    @classmethod
    def open(cls, path: Text) -> PermissionVersion: ...
