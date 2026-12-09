"""
Shared storage for multiple ordered sets.

A `SharedWarehouse` holds a single de-duplicated list of reserved items
(the "warehouse list"). Any number of `SharedLedger` objects can be
approved against one warehouse: every ledger keeps its own positions and
ordering with the same semantics as `OrderedSet`, while the items
themselves are stored only once, in the order the ledgers were approved.

    >>> warehouse = SharedWarehouse()
    >>> first = warehouse.ledger("first", ["a", "b", "c"])
    >>> second = warehouse.ledger("second", ["c", "d"])
    >>> list(warehouse)
    ['a', 'b', 'c', 'd']
    >>> list(second)
    ['c', 'd']

Reserving more items in one ledger never moves another ledger's tickets,
including negative-position ones:

    >>> second[-1]
    'd'
    >>> first.add("e")
    3
    >>> second[-1]
    'd'
"""
import itertools as it
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    MutableSet,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
    overload,
)

from ordered_set import OrderedSet, SLICE_ALL, _is_atomic

__all__ = ["Correction", "Misalignment", "SharedLedger", "SharedWarehouse"]

T = TypeVar("T")

_MISSING: Any = object()


@dataclass(frozen=True)
class Correction:
    """
    A record of one local correction: the ticket at `position` of
    `ledger` (or slot `position` of the warehouse when `ledger` is None)
    was re-issued from `old_item` to `new_item`.
    """

    sequence: int
    ledger: Optional[str]
    position: int
    old_item: Any
    new_item: Any
    old_slot: int
    new_slot: int


@dataclass(frozen=True)
class Misalignment:
    """
    A record of tickets that cannot jointly hold: `expected` is what the
    original ticket recorded, `found` is what it resolves to now.
    """

    ledger: Optional[str]
    position: int
    expected: Any
    found: Any
    detail: str


class SharedWarehouse:
    """
    One shared, de-duplicated list of reserved items, plus the ledgers
    that were approved against it.

    Items are stored once, in approval order, no matter how many ledgers
    reference them:

        >>> warehouse = SharedWarehouse()
        >>> warehouse.ledger("a", [1, 2, 3])
        SharedLedger([1, 2, 3], name='a')
        >>> warehouse.ledger("b", [3, 2, 4])
        SharedLedger([3, 2, 4], name='b')
        >>> list(warehouse)
        [1, 2, 3, 4]
    """

    def __init__(self, ledgers: Optional[Mapping[Any, Iterable[Any]]] = None):
        self.items: List[Any] = []
        self.map: Dict[Any, int] = {}
        self._ledgers: Dict[Any, "SharedLedger"] = {}
        self._log: List[Correction] = []
        self._history: Dict[int, List[Any]] = {}
        self.conflicts: List[Misalignment] = []
        if ledgers is not None:
            for name, initial in dict(ledgers).items():
                self.ledger(name, initial)

    @classmethod
    def from_ordered_sets(
        cls, *sets: Iterable[Any], names: Optional[Sequence[Any]] = None
    ) -> "SharedWarehouse":
        """
        Approve one ledger per given set, in the order the sets are
        passed. The warehouse list holds each distinct item once, in
        that approval order, and every ledger reads back with the
        original OrderedSet semantics.

            >>> warehouse = SharedWarehouse.from_ordered_sets(
            ...     OrderedSet([3, 1, 2]), OrderedSet([2, 5]),
            ...     names=["first", "second"],
            ... )
            >>> list(warehouse)
            [3, 1, 2, 5]
            >>> warehouse.get_ledger("second").to_ordered_set()
            OrderedSet([2, 5])
        """
        warehouse = cls()
        if names is None:
            names = ["ledger-%d" % (i + 1) for i in range(len(sets))]
        if len(names) != len(sets):
            raise ValueError("need one name per set")
        for name, initial in zip(names, sets):
            warehouse.ledger(name, initial)
        return warehouse

    def reserve(self, item: Any) -> int:
        """
        Reserve `item` in the warehouse list, returning its slot.
        Items that are equal (including equal-valued tuples and plain
        numbers) share a single slot.

            >>> warehouse = SharedWarehouse()
            >>> warehouse.reserve(1) == warehouse.reserve(True) == warehouse.reserve(1.0)
            True
            >>> warehouse.reserve((1, 2)) == warehouse.reserve((1.0, 2.0))
            True
            >>> len(warehouse)
            2
        """
        try:
            return self.map[item]
        except KeyError:
            slot = len(self.items)
            self.map[item] = slot
            self.items.append(item)
            return slot

    def slot_of(self, item: Any) -> int:
        """
        Return the warehouse slot of a reserved item, raising KeyError
        if the item was never reserved.
        """
        return self.map[item]

    def ledger(self, name: Any, initial: Optional[Iterable[Any]] = None) -> "SharedLedger":
        """
        Approve a new ledger called `name` against this warehouse.

            >>> warehouse = SharedWarehouse()
            >>> warehouse.ledger("a", [1, 2])
            SharedLedger([1, 2], name='a')
            >>> warehouse.ledger("a", [3])
            Traceback (most recent call last):
            ...
            ValueError: ledger 'a' already exists
        """
        if name in self._ledgers:
            raise ValueError("ledger %r already exists" % (name,))
        ledger = SharedLedger(initial, warehouse=self, name=name)
        self._ledgers[name] = ledger
        return ledger

    def get_ledger(self, name: Any) -> "SharedLedger":
        """
        Return the ledger approved under `name`, raising KeyError if
        there is none.
        """
        return self._ledgers[name]

    @property
    def ledgers(self) -> Dict[Any, "SharedLedger"]:
        """
        The approved ledgers, in approval order.
        """
        return dict(self._ledgers)

    def __len__(self) -> int:
        return len(self.items)

    def __contains__(self, item: Any) -> bool:
        return item in self.map

    def __iter__(self) -> Iterator[Any]:
        return iter(self.items)

    def __getitem__(self, slot):
        return self.items[slot]

    def __repr__(self) -> str:
        if not self.items:
            return "%s()" % self.__class__.__name__
        return "%s(%r)" % (self.__class__.__name__, self.items)

    def _normalize_slot(self, slot: Any) -> int:
        if not hasattr(slot, "__index__"):
            raise TypeError("slot must be an integer, got %r" % (slot,))
        slot = slot.__index__()
        count = len(self.items)
        if slot < 0:
            slot += count
        if slot < 0 or slot >= count:
            raise IndexError("slot %r out of range" % (slot,))
        return slot

    def correct_slot(self, slot: int, new_item: Any) -> Optional[Correction]:
        """
        Correct a reserved number at the warehouse level: every ledger
        referencing `slot` is re-issued to `new_item`, and the old
        version stays queryable through `history()`.

        If `new_item` is already reserved at a different slot, the
        tickets cannot jointly hold: nothing is changed, a Misalignment
        is recorded in `conflicts`, and None is returned.

            >>> warehouse = SharedWarehouse()
            >>> first = warehouse.ledger("first", ["a", "b"])
            >>> second = warehouse.ledger("second", ["b", "c"])
            >>> record = warehouse.correct_slot(1, "B")
            >>> record.old_item, record.new_item
            ('b', 'B')
            >>> list(first), list(second)
            (['a', 'B'], ['B', 'c'])
            >>> warehouse.history(1)
            ['b']
        """
        slot = self._normalize_slot(slot)
        old_item = self.items[slot]
        existing = self.map.get(new_item, _MISSING)
        if existing is not _MISSING:
            if existing == slot:
                return None
            self.conflicts.append(
                Misalignment(
                    ledger=None,
                    position=slot,
                    expected=new_item,
                    found=old_item,
                    detail="cannot correct slot %d to %r: already reserved at slot %d"
                    % (slot, new_item, existing),
                )
            )
            return None
        self.items[slot] = new_item
        del self.map[old_item]
        self.map[new_item] = slot
        self._history.setdefault(slot, []).append(old_item)
        record = Correction(
            sequence=len(self._log),
            ledger=None,
            position=slot,
            old_item=old_item,
            new_item=new_item,
            old_slot=slot,
            new_slot=slot,
        )
        self._log.append(record)
        for ledger in self._ledgers.values():
            ledger._slot_reassigned(slot, old_item, new_item)
        return record

    def replace_item(self, old_item: Any, new_item: Any) -> Optional[Correction]:
        """
        Correct the reserved number `old_item` to `new_item` at the
        warehouse level, raising KeyError if `old_item` is not reserved.

            >>> warehouse = SharedWarehouse()
            >>> warehouse.ledger("a", ["x", "y"])
            SharedLedger(['x', 'y'], name='a')
            >>> record = warehouse.replace_item("y", "z")
            >>> record.old_item, record.new_item
            ('y', 'z')
            >>> list(warehouse.get_ledger("a"))
            ['x', 'z']
        """
        return self.correct_slot(self.map[old_item], new_item)

    def affected(self, item: Any) -> List[Tuple[Any, int]]:
        """
        The (ledger, position) pairs currently holding `item`, in
        approval order. Raises KeyError if `item` is not reserved.

            >>> warehouse = SharedWarehouse()
            >>> warehouse.ledger("a", ["x", "y"])
            SharedLedger(['x', 'y'], name='a')
            >>> warehouse.ledger("b", ["y", "z"])
            SharedLedger(['y', 'z'], name='b')
            >>> warehouse.affected("y")
            [('a', 1), ('b', 0)]
        """
        self.map[item]  # raise KeyError early for unreserved items
        return [
            (name, ledger.index(item))
            for name, ledger in self._ledgers.items()
            if item in ledger
        ]

    def ledgers_with(self, item: Any) -> List[Any]:
        """
        The names of the ledgers that currently hold `item`, in
        approval order.
        """
        return [name for name, ledger in self._ledgers.items() if item in ledger]

    def history(self, slot: int) -> List[Any]:
        """
        The superseded versions of a warehouse slot, oldest first.
        """
        return list(self._history.get(self._normalize_slot(slot), ()))

    def corrections(self, ledger: Optional[Any] = None) -> List[Correction]:
        """
        All correction records, oldest first. With `ledger`, only the
        corrections issued against that ledger.
        """
        if ledger is None:
            return list(self._log)
        return [record for record in self._log if record.ledger == ledger]

    def verify(self) -> List[Misalignment]:
        """
        A full re-review of the warehouse and every approved ledger.
        Returns the tickets and records that cannot jointly hold; an
        empty list means everything is consistent.
        """
        problems: List[Misalignment] = []
        rebuilt: Dict[Any, int] = {}
        for slot, item in enumerate(self.items):
            if item in rebuilt:
                problems.append(
                    Misalignment(
                        ledger=None,
                        position=slot,
                        expected=rebuilt[item],
                        found=slot,
                        detail="slot %d duplicates reserved item %r" % (slot, item),
                    )
                )
            else:
                rebuilt[item] = slot
        if rebuilt != self.map:
            for item in set(rebuilt) | set(self.map):
                expected = rebuilt.get(item)
                found = self.map.get(item)
                if expected != found:
                    problems.append(
                        Misalignment(
                            ledger=None,
                            position=found if found is not None else -1,
                            expected=expected,
                            found=found,
                            detail="warehouse map disagrees with the warehouse list for %r"
                            % (item,),
                        )
                    )
        for ledger in self._ledgers.values():
            problems.extend(ledger.verify())
        return problems

    def to_ordered_set(self) -> OrderedSet:
        """
        The whole warehouse list as one OrderedSet, in approval order.
        """
        return OrderedSet(self.items)


class SharedLedger(MutableSet[T], Sequence[T]):
    """
    An ordered set whose entries live in a shared `SharedWarehouse`.

    A SharedLedger behaves like an `OrderedSet` -- same indexing,
    negative positions, fancy indexing, `index()`, set operations --
    but the items themselves are stored once in the shared warehouse
    list. Ledgers built over contiguous stretches of reserved slots
    (such as million-item candidate ranges) stay compact: they cost
    O(1) extra memory until they are locally modified.

    Usually ledgers are approved through `SharedWarehouse.ledger()`;
    a SharedLedger can also stand alone with a private warehouse:

        >>> led = SharedLedger("abracadabra")
        >>> led
        SharedLedger(['a', 'b', 'r', 'c', 'd'])
        >>> led[-1]
        'd'
        >>> led.index([["a", "b"], "c"])
        [[0, 1], 3]
    """

    def __init__(
        self,
        initial: Optional[Iterable[T]] = None,
        *,
        warehouse: Optional[SharedWarehouse] = None,
        name: Optional[Any] = None,
    ):
        self.name = name
        self._warehouse = warehouse if warehouse is not None else SharedWarehouse()
        self._slots: Union[List[int], range] = []
        self._map: Optional[Dict[T, int]] = {}
        self._overrides: Optional[Dict[int, int]] = None
        self._tail: Optional[List[int]] = None
        self._delta: Optional[Dict[T, Optional[int]]] = None
        self._has_duplicates = False
        if initial is not None:
            self._build(initial)

    @property
    def warehouse(self) -> SharedWarehouse:
        """
        The warehouse this ledger's items are reserved in.
        """
        return self._warehouse

    def _build(self, initial: Iterable[T]) -> None:
        warehouse = self._warehouse
        slots: List[int] = []
        identical = True
        start = 0
        mapping: Dict[T, int] = {}
        for item in initial:
            slot = warehouse.reserve(item)
            if identical:
                position = len(slots)
                if position == 0:
                    start = slot
                if slot == start + position:
                    # Consecutive slots cannot repeat, so no de-duplication
                    # map is needed on this path.
                    slots.append(slot)
                    continue
                identical = False
                mapping = {warehouse.items[s]: q for q, s in enumerate(slots)}
            if item in mapping:
                continue
            mapping[item] = len(slots)
            slots.append(slot)
        if identical:
            self._slots = range(start, start + len(slots))
            self._map = None
            self._overrides = {}
            self._tail = []
            self._delta = {}
        else:
            self._slots = slots
            self._map = mapping

    @property
    def _compact(self) -> bool:
        return self._overrides is not None

    def _maybe_compact(self) -> None:
        if self._compact:
            return
        slots = self._slots
        if not isinstance(slots, list) or not slots:
            return
        start = slots[0]
        for position, slot in enumerate(slots):
            if slot != start + position:
                return
        self._slots = range(start, start + len(slots))
        self._map = None
        self._overrides = {}
        self._tail = []
        self._delta = {}

    def _materialize(self) -> None:
        if not self._compact:
            return
        base = self._slots
        assert isinstance(base, range)
        overrides = self._overrides or {}
        slots = [overrides.get(p, base[p]) for p in range(len(base))]
        slots.extend(self._tail or ())
        self._slots = slots
        self._overrides = None
        self._tail = None
        self._delta = None
        self._rebuild_map()

    def _rebuild_map(self) -> None:
        slots = self._slots
        assert isinstance(slots, list)
        items = self._warehouse.items
        mapping: Dict[T, int] = {}
        duplicates = False
        for position, slot in enumerate(slots):
            item = items[slot]
            if item in mapping:
                duplicates = True
            else:
                mapping[item] = position
        self._map = mapping
        self._has_duplicates = duplicates

    def _normalize_position(self, position: Any) -> int:
        if not hasattr(position, "__index__"):
            raise TypeError("position must be an integer, got %r" % (position,))
        pos = position.__index__()
        count = len(self)
        if pos < 0:
            pos += count
        if pos < 0 or pos >= count:
            raise IndexError("position %r out of range" % (position,))
        return pos

    def _slot_at(self, pos: int) -> int:
        if self._compact:
            base = self._slots
            assert isinstance(base, range)
            if pos < len(base):
                return (self._overrides or {}).get(pos, base[pos])
            return (self._tail or [])[pos - len(base)]
        slots = self._slots
        assert isinstance(slots, list)
        return slots[pos]

    def _item_at(self, pos: int) -> T:
        return self._warehouse.items[self._slot_at(pos)]

    def _find(self, key: T) -> Optional[int]:
        delta = self._delta or {}
        pos = delta.get(key, _MISSING)
        if pos is not _MISSING:
            return pos
        slot = self._warehouse.map.get(key, _MISSING)
        if slot is _MISSING:
            return None
        base = self._slots
        assert isinstance(base, range)
        pos = slot - base.start
        if 0 <= pos < len(base) and pos not in (self._overrides or {}):
            return pos
        return None

    def _slot_positions(self, slot: int) -> List[int]:
        positions: List[int] = []
        if self._compact:
            base = self._slots
            assert isinstance(base, range)
            pos = slot - base.start
            if 0 <= pos < len(base) and pos not in (self._overrides or {}):
                positions.append(pos)
            positions.extend(
                q for q, s in (self._overrides or {}).items() if s == slot
            )
            base_len = len(base)
            positions.extend(
                base_len + j for j, s in enumerate(self._tail or ()) if s == slot
            )
        else:
            slots = self._slots
            assert isinstance(slots, list)
            positions.extend(q for q, s in enumerate(slots) if s == slot)
        return positions

    def _find_slot_position(self, slot: int, exclude: Optional[int] = None) -> Optional[int]:
        for pos in self._slot_positions(slot):
            if pos != exclude:
                return pos
        return None

    def __len__(self) -> int:
        if self._compact:
            return len(self._slots) + len(self._tail or ())
        return len(self._slots)

    def __contains__(self, key: Any) -> bool:
        if self._compact:
            return self._find(key) is not None
        assert self._map is not None
        return key in self._map

    def __iter__(self) -> Iterator[T]:
        items = self._warehouse.items
        if self._compact:
            base = self._slots
            assert isinstance(base, range)
            overrides = self._overrides or {}
            for pos in range(len(base)):
                yield items[overrides.get(pos, base[pos])]
            for slot in self._tail or ():
                yield items[slot]
        else:
            slots = self._slots
            assert isinstance(slots, list)
            for slot in slots:
                yield items[slot]

    def __reversed__(self) -> Iterator[T]:
        items = self._warehouse.items
        if self._compact:
            for slot in reversed(self._tail or ()):
                yield items[slot]
            base = self._slots
            assert isinstance(base, range)
            overrides = self._overrides or {}
            for pos in range(len(base) - 1, -1, -1):
                yield items[overrides.get(pos, base[pos])]
        else:
            slots = self._slots
            assert isinstance(slots, list)
            for slot in reversed(slots):
                yield items[slot]

    @property
    def items(self) -> List[T]:
        """
        The ledger's items as a list, in this ledger's order.
        """
        return list(self)

    @property
    def map(self) -> Dict[T, int]:
        """
        A mapping of each item to its position in this ledger.
        """
        if self._map is None:
            mapping: Dict[T, int] = {}
            for pos in range(len(self)):
                item = self._item_at(pos)
                if item not in mapping:
                    mapping[item] = pos
            self._map = mapping
        return self._map

    @overload
    def __getitem__(self, index: slice) -> "SharedLedger[T]":
        ...

    @overload
    def __getitem__(self, index: Sequence[int]) -> List[T]:
        ...

    @overload
    def __getitem__(self, index: int) -> T:
        ...

    # concrete implementation
    def __getitem__(self, index):
        """
        Get the item at a given index, with the same semantics as
        `OrderedSet.__getitem__`: slices give a new SharedLedger,
        iterables of indices give a list (duplicates included), and
        integers -- including negative positions -- give one item.

            >>> led = SharedLedger(["a", "b", "c"])
            >>> led[-1]
            'c'
            >>> led[[0, 0, -1]]
            ['a', 'a', 'c']
            >>> led[1:]
            SharedLedger(['b', 'c'])
        """
        if isinstance(index, slice) and index == SLICE_ALL:
            return self.copy()
        elif isinstance(index, Iterable):
            return [self._item_at(self._normalize_position(i)) for i in index]
        elif isinstance(index, slice) or hasattr(index, "__index__"):
            if isinstance(index, slice):
                positions = range(*index.indices(len(self)))
                return self.__class__(
                    (self._item_at(p) for p in positions), warehouse=self._warehouse
                )
            return self._item_at(self._normalize_position(index))
        else:
            raise TypeError("Don't know how to index a SharedLedger by %r" % index)

    def copy(self) -> "SharedLedger[T]":
        """
        Return a copy of this ledger. The copy is independent -- its own
        positions and order -- but shares the warehouse list.
        """
        return self.__class__(self, warehouse=self._warehouse)

    def add(self, key: T) -> int:
        """
        Add `key` to this ledger, then return its position. If `key` is
        already in the ledger, return the position it already had.

            >>> led = SharedLedger()
            >>> led.add(3)
            0
            >>> led.add(3)
            0
        """
        if self._compact:
            pos = self._find(key)
            if pos is not None:
                return pos
            slot = self._warehouse.reserve(key)
            base = self._slots
            tail = self._tail
            assert isinstance(base, range) and tail is not None
            pos = len(base) + len(tail)
            tail.append(slot)
            assert self._delta is not None
            self._delta[key] = pos
            if self._map is not None:
                self._map[key] = pos
            return pos
        assert self._map is not None
        if key not in self._map:
            slots = self._slots
            assert isinstance(slots, list)
            self._map[key] = len(slots)
            slots.append(self._warehouse.reserve(key))
        return self._map[key]

    append = add

    def update(self, sequence: Iterable[T]) -> int:
        """
        Update the ledger with the given iterable, then return the
        position of the last element inserted.

            >>> led = SharedLedger([1, 2, 3])
            >>> led.update([3, 1, 5, 1, 4])
            4
            >>> led
            SharedLedger([1, 2, 3, 5, 4])
        """
        was_empty = len(self) == 0
        item_index = 0
        try:
            for item in sequence:
                item_index = self.add(item)
        except TypeError:
            raise ValueError(f"Argument needs to be an iterable, got {type(sequence)}")
        if was_empty:
            self._maybe_compact()
        return item_index

    @overload
    def index(self, key: Sequence[T]) -> List[int]:
        ...

    @overload
    def index(self, key: T) -> int:
        ...

    # concrete implementation
    def index(self, key):
        """
        Get the position of a given entry, raising a KeyError if it is
        not present. `key` can be an iterable of entries (nested
        iterables work, too), in which case this returns a list of
        positions. Strings and tuples are treated as single entries.

            >>> led = SharedLedger(["a", "b", "c"])
            >>> led.index("b")
            1
            >>> led.index([["a", "b"], "c"])
            [[0, 1], 2]
        """
        if isinstance(key, Iterable) and not _is_atomic(key):
            return [self.index(subkey) for subkey in key]
        if self._compact:
            pos = self._find(key)
            if pos is None:
                raise KeyError(key)
            return pos
        assert self._map is not None
        return self._map[key]

    # Provide some compatibility with pd.Index
    get_loc = index
    get_indexer = index

    def slot(self, position: int) -> int:
        """
        The warehouse slot that a position of this ledger resolves to.
        Negative positions count from the end of this ledger.

            >>> warehouse = SharedWarehouse()
            >>> led = warehouse.ledger("x", ["a", "b"])
            >>> led.slot(-1) == warehouse.slot_of("b")
            True
        """
        return self._slot_at(self._normalize_position(position))

    def source(self, item: T) -> int:
        """
        The warehouse slot an entry of this ledger comes from, raising
        KeyError if the entry is not in this ledger.
        """
        if item not in self:
            raise KeyError(item)
        return self._warehouse.map[item]

    def correct(self, position: int, new_item: T) -> Optional[Correction]:
        """
        Re-issue the ticket at `position` (negative positions count from
        the end of this ledger) from its current item to `new_item`.
        Only this ledger changes; other ledgers keep their tickets, and
        the correction is logged on the warehouse.

        Returns the Correction record, or None if the position already
        held `new_item`.

            >>> warehouse = SharedWarehouse()
            >>> first = warehouse.ledger("first", ["a", "b"])
            >>> second = warehouse.ledger("second", ["b", "c"])
            >>> record = first.correct(-1, "B")
            >>> record.position, record.old_item, record.new_item
            (1, 'b', 'B')
            >>> list(first), list(second)
            (['a', 'B'], ['b', 'c'])
            >>> warehouse.affected("b")
            [('second', 0)]
        """
        pos = self._normalize_position(position)
        warehouse = self._warehouse
        old_slot = self._slot_at(pos)
        old_item = warehouse.items[old_slot]
        new_slot = warehouse.reserve(new_item)
        if new_slot == old_slot:
            return None
        if self._compact:
            self._correct_compact(pos, old_slot, old_item, new_slot, new_item)
        else:
            self._correct_materialized(pos, old_slot, old_item, new_slot, new_item)
        record = Correction(
            sequence=len(warehouse._log),
            ledger=self.name,
            position=pos,
            old_item=old_item,
            new_item=new_item,
            old_slot=old_slot,
            new_slot=new_slot,
        )
        warehouse._log.append(record)
        return record

    def _correct_compact(
        self, pos: int, old_slot: int, old_item: T, new_slot: int, new_item: T
    ) -> None:
        warehouse = self._warehouse
        base = self._slots
        overrides = self._overrides
        tail = self._tail
        delta = self._delta
        assert (
            isinstance(base, range)
            and overrides is not None
            and tail is not None
            and delta is not None
        )
        base_len = len(base)
        if pos < base_len:
            overrides[pos] = new_slot
        else:
            tail[pos - base_len] = new_slot
        other = self._find_slot_position(old_slot, exclude=pos)
        if other is None:
            delta[old_item] = None
            if self._map is not None:
                self._map.pop(old_item, None)
        else:
            delta[old_item] = other
            if self._map is not None:
                self._map[old_item] = other
        existing = self._find(new_item)
        if existing is not None:
            self._has_duplicates = True
            warehouse.conflicts.append(
                Misalignment(
                    ledger=self.name,
                    position=pos,
                    expected=old_item,
                    found=new_item,
                    detail="correcting position %d to %r duplicates position %d"
                    % (pos, new_item, existing),
                )
            )
        else:
            delta[new_item] = pos
            if self._map is not None:
                self._map[new_item] = pos

    def _correct_materialized(
        self, pos: int, old_slot: int, old_item: T, new_slot: int, new_item: T
    ) -> None:
        warehouse = self._warehouse
        slots = self._slots
        assert isinstance(slots, list)
        slots[pos] = new_slot
        if self._has_duplicates:
            self._rebuild_map()
            return
        assert self._map is not None
        del self._map[old_item]
        existing = self._map.get(new_item)
        if existing is not None:
            self._has_duplicates = True
            warehouse.conflicts.append(
                Misalignment(
                    ledger=self.name,
                    position=pos,
                    expected=old_item,
                    found=new_item,
                    detail="correcting position %d to %r duplicates position %d"
                    % (pos, new_item, existing),
                )
            )
        else:
            self._map[new_item] = pos

    def _slot_reassigned(self, slot: int, old_item: T, new_item: T) -> None:
        positions = self._slot_positions(slot)
        if not positions:
            return
        warehouse = self._warehouse
        first = positions[0]
        for pos in positions[1:]:
            self._has_duplicates = True
            warehouse.conflicts.append(
                Misalignment(
                    ledger=self.name,
                    position=pos,
                    expected=old_item,
                    found=new_item,
                    detail="slot %d was corrected to %r, duplicating position %d"
                    % (slot, new_item, first),
                )
            )
        if self._compact:
            delta = self._delta
            assert delta is not None
            delta[old_item] = None
            delta[new_item] = first
            if self._map is not None:
                self._map.pop(old_item, None)
                self._map[new_item] = first
        else:
            assert self._map is not None
            self._map.pop(old_item, None)
            if new_item not in self._map:
                self._map[new_item] = first

    def corrections(self) -> List[Correction]:
        """
        The corrections issued against this ledger, oldest first.
        """
        return self._warehouse.corrections(self.name)

    def verify(self) -> List[Misalignment]:
        """
        Re-review every ticket of this ledger against the warehouse
        list. Returns the positions and records that cannot jointly
        hold; an empty list means the ledger is consistent.
        """
        problems: List[Misalignment] = []
        warehouse_items = self._warehouse.items
        if self._compact:
            base = self._slots
            assert isinstance(base, range)
            slots: Union[List[int], range] = list(base)
            assert isinstance(slots, list)
            for pos, slot in (self._overrides or {}).items():
                slots[pos] = slot
            slots.extend(self._tail or ())
        else:
            slots = self._slots
        held = [warehouse_items[slot] for slot in slots]
        count = len(held)
        resolved = dict(zip(held, range(count)))
        if len(resolved) != count:
            resolved = {}
            for pos, item in enumerate(held):
                if item in resolved:
                    problems.append(
                        Misalignment(
                            ledger=self.name,
                            position=pos,
                            expected=resolved[item],
                            found=pos,
                            detail="position %d duplicates %r from position %d"
                            % (pos, item, resolved[item]),
                        )
                    )
                else:
                    resolved[item] = pos
        recorded = self._map if self._map is not None else resolved
        if recorded is not resolved and recorded != resolved:
            for item in set(recorded) | set(resolved):
                expected = resolved.get(item)
                found = recorded.get(item)
                if expected != found:
                    problems.append(
                        Misalignment(
                            ledger=self.name,
                            position=found if found is not None else -1,
                            expected=expected,
                            found=found,
                            detail="recorded position of %r disagrees with the warehouse list"
                            % (item,),
                        )
                    )
        return problems

    def pop(self, index: int = -1) -> T:
        """
        Remove and return item at position `index` (default last).

        Raises KeyError if the ledger is empty.
        Raises IndexError if the position is out of range.

            >>> led = SharedLedger([1, 2, 3])
            >>> led.pop()
            3
            >>> led.pop(0)
            1
            >>> led
            SharedLedger([2])
        """
        if len(self) == 0:
            raise KeyError("Set is empty")
        self._materialize()
        pos = self._normalize_position(index)
        slots = self._slots
        assert isinstance(slots, list)
        elem = self._warehouse.items[slots[pos]]
        del slots[pos]
        self._rebuild_map()
        return elem

    def discard(self, key: T) -> None:
        """
        Remove an element. Do not raise an exception if absent.

            >>> led = SharedLedger([1, 2, 3])
            >>> led.discard(2)
            >>> led
            SharedLedger([1, 3])
            >>> led.discard(2)
            >>> led
            SharedLedger([1, 3])
        """
        if key in self:
            self._materialize()
            assert self._map is not None
            slots = self._slots
            assert isinstance(slots, list)
            del slots[self._map[key]]
            self._rebuild_map()

    def clear(self) -> None:
        """
        Remove all items from this ledger.
        """
        self._slots = []
        self._map = {}
        self._overrides = None
        self._tail = None
        self._delta = None
        self._has_duplicates = False

    def __repr__(self) -> str:
        if not self:
            return "%s()" % self.__class__.__name__
        if self.name is not None:
            return "%s(%r, name=%r)" % (
                self.__class__.__name__,
                list(self),
                self.name,
            )
        return "%s(%r)" % (self.__class__.__name__, list(self))

    def __eq__(self, other: object) -> bool:
        """
        Returns true if the containers have the same items. If `other`
        is a Sequence, then order is checked, otherwise it is ignored.

            >>> SharedLedger([1, 3, 2]) == [1, 3, 2]
            True
            >>> SharedLedger([1, 3, 2]) == [1, 2, 3]
            False
            >>> SharedLedger([1, 3, 2]) == OrderedSet([1, 3, 2])
            True
        """
        if isinstance(other, Sequence):
            return list(self) == list(other)
        try:
            other_as_set = set(other)
        except TypeError:
            return False
        else:
            return set(self) == other_as_set

    def union(self, *sets: Iterable[T]) -> "SharedLedger[T]":
        """
        Combines all unique items. Each item's order is defined by its
        first appearance. The result shares this ledger's warehouse.
        """
        cls: type = SharedLedger
        warehouse = None
        if isinstance(self, SharedLedger):
            cls = self.__class__
            warehouse = self._warehouse
        containers = map(list, it.chain([self], sets))
        items = it.chain.from_iterable(containers)
        return cls(items, warehouse=warehouse)

    def __and__(self, other: Iterable[T]) -> "SharedLedger[T]":
        # the parent implementation of this is backwards
        return self.intersection(other)

    def intersection(self, *sets: Iterable[T]) -> "SharedLedger[T]":
        """
        Returns elements in common between all sets. Order is defined
        only by the first set.
        """
        cls: type = SharedLedger
        warehouse = None
        items: Iterable[T] = self
        if isinstance(self, SharedLedger):
            cls = self.__class__
            warehouse = self._warehouse
        if sets:
            common = set.intersection(*map(set, sets))
            items = (item for item in self if item in common)
        return cls(items, warehouse=warehouse)

    def difference(self, *sets: Iterable[T]) -> "SharedLedger[T]":
        """
        Returns all elements that are in this ledger but not the others.
        """
        cls: type = SharedLedger
        warehouse = None
        items: Iterable[T] = self
        if isinstance(self, SharedLedger):
            cls = self.__class__
            warehouse = self._warehouse
        if sets:
            other = set.union(*map(set, sets))
            items = (item for item in self if item not in other)
        return cls(items, warehouse=warehouse)

    def issubset(self, other: Iterable[T]) -> bool:
        """
        Report whether another container contains this ledger.
        """
        if len(self) > len(other):
            return False
        return all(item in other for item in self)

    def issuperset(self, other: Iterable[T]) -> bool:
        """
        Report whether this ledger contains another container.
        """
        if len(self) < len(other):
            return False
        return all(item in self for item in other)

    def symmetric_difference(self, other: Iterable[T]) -> "SharedLedger[T]":
        """
        Return the symmetric difference of two containers as a new
        ledger, with elements from `self` preceding elements from
        `other`.
        """
        cls: type = SharedLedger
        warehouse = None
        if isinstance(self, SharedLedger):
            cls = self.__class__
            warehouse = self._warehouse
        diff1 = cls(self, warehouse=warehouse).difference(other)
        diff2 = cls(other, warehouse=warehouse).difference(self)
        return diff1.union(diff2)

    def _update_items(self, items: List[T]) -> None:
        self._slots = [self._warehouse.reserve(item) for item in items]
        self._overrides = None
        self._tail = None
        self._delta = None
        self._rebuild_map()

    def difference_update(self, *sets: Iterable[T]) -> None:
        """
        Update this ledger to remove items from one or more other
        containers.
        """
        items_to_remove = set()  # type: set
        for other in sets:
            items_to_remove |= set(other)
        self._update_items([item for item in self if item not in items_to_remove])

    def intersection_update(self, other: Iterable[T]) -> None:
        """
        Update this ledger to keep only items in another container,
        preserving their order in this ledger.
        """
        other = set(other)
        self._update_items([item for item in self if item in other])

    def symmetric_difference_update(self, other: Iterable[T]) -> None:
        """
        Update this ledger to remove items from another container, then
        add items from the other container that were not present in
        this ledger.
        """
        other_as_set = set(other)
        items_to_add = [item for item in other if item not in self]
        self._update_items(
            [item for item in self if item not in other_as_set] + items_to_add
        )

    def to_ordered_set(self) -> OrderedSet:
        """
        Read this ledger back as a plain OrderedSet.

            >>> warehouse = SharedWarehouse()
            >>> warehouse.ledger("x", [3, 1, 2]).to_ordered_set()
            OrderedSet([3, 1, 2])
        """
        return OrderedSet(self)
