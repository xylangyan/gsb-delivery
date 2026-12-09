from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Set
from typing import Text
from typing import Tuple


class ReadingPermission(object):
    han: Text
    segment: Text
    index: int
    reading: Text
    source: Optional[Text]

    def __init__(self, han: Text, segment: Text, index: int,
                 reading: Text, source: Optional[Text]) -> None: ...

    @property
    def is_phrase(self) -> bool: ...

    @property
    def is_single(self) -> bool: ...


class _Node(object):
    children: Dict[Text, _Node]
    readings: Optional[Dict[int, List[Text]]]
    sources: Optional[Dict[int, Text]]
    key: Optional[Tuple[Any, ...]]


class PermissionStore(object):
    def __init__(self) -> None: ...

    @property
    def empty_root(self) -> _Node: ...

    def _intern(self, node: _Node) -> _Node: ...

    def get(self, root: _Node, segment: Text, index: int
            ) -> Optional[List[Text]]: ...

    def source(self, root: _Node, segment: Text, index: int
               ) -> Optional[Text]: ...

    def put(self, root: _Node, segment: Text,
            readings: Dict[int, Any],
            sources: Optional[Dict[int, Text]] = ...) -> _Node: ...

    def remove(self, root: _Node, segment: Text) -> _Node: ...

    def longest_prefix(self, root: _Node, text: Text,
                       start: int = ...) -> Optional[Text]: ...

    def contains(self, root: _Node, segment: Text) -> bool: ...

    def segments(self, root: _Node) -> List[Text]: ...

    def changed_segments(self, old_root: _Node,
                         new_root: _Node) -> Set[Text]: ...

    def node_count(self) -> int: ...

    def reachable_node_count(self, root: _Node) -> int: ...

    def _walk(self, root: _Node, segment: Text) -> Optional[_Node]: ...

    def _path(self, root: _Node,
              segment: Text) -> Tuple[List[_Node], List[Text]]: ...
