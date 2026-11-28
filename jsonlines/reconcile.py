"""
Reconciliation (对账) reading mode for the jsonlines :py:class:`Reader`.

This module adds a reconciliation layer on top of a sequential
:py:class:`jsonlines.Reader`. The underlying file can only be read once,
from the top, so the reader is drained a single time when the
:py:class:`Reconciliation` is created. Every physical line of the original
file occupies a line number, including empty and corrupt lines; valid
detail lines are indexed by their purchase order so that downstream code
can look up the original physical line number again.

A valid detail line is a JSON object with

- a purchase order (string),
- a supplier field that is *present* (the value may be JSON ``null``,
  which settles as its own supplier group; lines where the field is
  missing entirely cannot take part in settlement), and
- an integer amount in cents.

Settlement statements list their purchase orders and the amount to settle
per supplier. Each purchase order appears on at most one statement, and
each order must be assigned to exactly one physical line that actually
appeared in the file. Within a statement, the per-supplier sums of the
chosen lines must match the statement exactly.

Both the supplier and the amount of a chosen line must be backed by
vouchers. A voucher attests one field for a set of physical lines. A
voucher may back alternative lines of different statements, but within a
single payment result each voucher id may be used only once. Statements
that share vouchers are checked together as one connected region; if no
ledger-consistent payment arrangement exists for the region, the whole
region is frozen. Statements that share no vouchers with others pay out
on their own.

A line is only released downstream when *every* ledger-consistent payment
arrangement of its region assigns the same physical line to its purchase
order. If the line is unique but the usable vouchers vary between
arrangements, all vouchers that can actually support the line are listed.
This is decided with targeted satisfiability checks; the full set of
payment arrangements is never enumerated.

Vouchers may arrive late, be re-sent, or be revoked. Re-sending a voucher
with the same id and content counts as a single copy. Once a voucher id
has been revoked, the original voucher can never be (re-)activated under
that id, even if the revocation arrived first; re-signing requires a new
voucher id.

Only regions affected by newly arrived statements or voucher events are
re-checked; the original file is never re-read and unrelated statements
are never recomputed. Downstream receives the payable / pending / frozen
changes of a settlement round as a single batch from
:py:meth:`Reconciliation.settle`.
"""

import enum
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

import attr

from .jsonlines import InvalidLineError, Reader

#: Voucher field attesting the supplier of a detail line.
SUPPLIER = "supplier"

#: Voucher field attesting the amount of a detail line.
AMOUNT = "amount"

_VOUCHER_FIELDS = frozenset({SUPPLIER, AMOUNT})

#: Sentinel for :py:meth:`Reconciliation.payable` meaning “all suppliers”.
ANY_SUPPLIER: Any = object()


class ChangeType(enum.Enum):
    """
    Disposition of a purchase order within a settlement batch.
    """

    #: The order is assigned to a unique physical line and can be paid.
    PAYABLE = "payable"

    #: The region is solvable, but the order maps to different physical
    #: lines in different arrangements; it needs manual review.
    PENDING = "pending"

    #: The region has no ledger-consistent payment arrangement at all.
    FROZEN = "frozen"


@attr.s(frozen=True, auto_attribs=True)
class VoucherUse:
    """
    A voucher that can support one field of a released line.
    """

    #: The attested field (``"supplier"`` or ``"amount"``).
    field: str

    #: The voucher id.
    voucher_id: str


@attr.s(frozen=True, auto_attribs=True)
class PayableLine:
    """
    A released detail line, traceable back to the original file.
    """

    #: The statement this payment belongs to.
    statement_id: str

    #: The purchase order being settled.
    purchase_order: str

    #: The physical line number in the original file (1-based).
    lineno: int

    #: The supplier of the line (``None`` for an explicit JSON ``null``).
    supplier: Optional[str]

    #: The integer amount in cents.
    amount: int

    #: All vouchers that can support this line in at least one
    #: ledger-consistent payment arrangement.
    vouchers: Tuple[VoucherUse, ...]


@attr.s(frozen=True, auto_attribs=True)
class Change:
    """
    A single disposition change within a settlement batch.
    """

    #: The affected statement.
    statement_id: str

    #: The affected purchase order.
    purchase_order: str

    #: The new disposition.
    type: ChangeType

    #: The released line; only set when ``type`` is
    #: :py:attr:`ChangeType.PAYABLE`.
    line: Optional[PayableLine]


@attr.s(frozen=True, auto_attribs=True)
class FrozenProblem:
    """
    Why one purchase order of a frozen region cannot be settled.
    """

    #: The affected statement.
    statement_id: str

    #: The affected purchase order.
    purchase_order: str

    #: ``(lineno, field)`` pairs of candidate lines that lack a live
    #: voucher for that field (缺证).
    missing_vouchers: Tuple[Tuple[int, str], ...]

    #: Human-readable summary of the problem.
    detail: str


@attr.s(frozen=True, auto_attribs=True)
class FrozenRegion:
    """
    A connected group of statements frozen together (冻结的一片).
    """

    #: All statements in the frozen region.
    statement_ids: Tuple[str, ...]

    #: All purchase orders in the frozen region.
    purchase_orders: Tuple[str, ...]

    #: Per-order problems (missing vouchers or conflicts).
    problems: Tuple[FrozenProblem, ...]

    #: Voucher ids that more than one statement of the region could use
    #: (the source of cross-statement conflicts).
    contended_vouchers: Tuple[str, ...]


@attr.s(frozen=True, auto_attribs=True)
class SettlementBatch:
    """
    The outcome of one :py:meth:`Reconciliation.settle` round.

    Downstream receives this as a single batch; intermediate results of
    partially settled statements are never emitted.
    """

    #: Disposition changes since the previous batch.
    changes: Tuple[Change, ...]

    #: Regions that are frozen after this round (and were re-checked in
    #: this round).
    frozen_regions: Tuple[FrozenRegion, ...]


@attr.s(frozen=True, auto_attribs=True)
class _DetailLine:
    lineno: int
    purchase_order: str
    supplier: Optional[str]
    amount: int


@attr.s(frozen=True, auto_attribs=True)
class _Voucher:
    voucher_id: str
    field: str
    lines: FrozenSet[int]


@attr.s(frozen=True, auto_attribs=True)
class _Option:
    """
    One candidate line of a purchase order, with its live vouchers.
    """

    lineno: int
    supplier: Optional[str]
    amount: int
    amount_vouchers: Tuple[str, ...]
    supplier_vouchers: Tuple[str, ...]


@attr.s(frozen=True, auto_attribs=True)
class _Choice:
    """
    A fully vouched assignment of one purchase order to one line.
    """

    lineno: int
    amount_voucher: str
    supplier_voucher: str


@attr.s(auto_attribs=True)
class _Statement:
    statement_id: str
    purchase_orders: Tuple[str, ...]
    amounts: Dict[Optional[str], int]


# Disposition: (change type, released line if payable).
_Disposition = Tuple[ChangeType, Optional[PayableLine]]

# Constraint predicate on a choice, used for targeted existence checks.
_Predicate = Callable[[_Choice], bool]


class Reconciliation:
    """
    Reconciliation view over a sequentially read jsonlines file.

    The given :py:class:`jsonlines.Reader` is drained exactly once, from
    its current position to the end; normal reading of the reader is no
    longer possible afterwards. Statements and voucher events are then
    registered with :py:meth:`add_statement`, :py:meth:`add_voucher` and
    :py:meth:`revoke_voucher`, and each :py:meth:`settle` call re-checks
    only the affected regions and returns the resulting changes as one
    batch.

    :param reader: the reader to drain (exactly once)
    :param po_key: object key of the purchase order
    :param supplier_key: object key of the supplier
    :param amount_key: object key of the integer cent amount
    """

    def __init__(
        self,
        reader: Reader,
        *,
        po_key: str = "po",
        supplier_key: str = "supplier",
        amount_key: str = "amount",
    ) -> None:
        self._lines_by_po: Dict[str, List[_DetailLine]] = {}
        self._lines_by_no: Dict[int, _DetailLine] = {}
        self._statements: Dict[str, _Statement] = {}
        self._po_to_statement: Dict[str, str] = {}
        self._vouchers: Dict[str, _Voucher] = {}
        self._revoked_voucher_ids: Set[str] = set()
        self._line_statements: Dict[int, Set[str]] = {}
        self._dispositions: Dict[Tuple[str, str], _Disposition] = {}
        self._dirty: Set[str] = set()
        self._drain(
            reader, po_key=po_key, supplier_key=supplier_key, amount_key=amount_key
        )

    def _drain(
        self, reader: Reader, *, po_key: str, supplier_key: str, amount_key: str
    ) -> None:
        lineno = 0
        while True:
            lineno += 1
            try:
                value = reader.read(allow_none=True)
            except InvalidLineError:
                # Empty and corrupt lines still occupy their line number.
                continue
            except EOFError:
                break
            if not isinstance(value, dict):
                continue
            po = value.get(po_key)
            if not isinstance(po, str):
                continue
            if supplier_key not in value:
                # Lines without the supplier field cannot be settled.
                continue
            supplier = value[supplier_key]
            if supplier is not None and not isinstance(supplier, str):
                continue
            amount = value.get(amount_key)
            if not isinstance(amount, int) or isinstance(amount, bool):
                continue
            line = _DetailLine(lineno, po, supplier, amount)
            self._lines_by_po.setdefault(po, []).append(line)
            self._lines_by_no[lineno] = line

    # -- events ---------------------------------------------------------

    def add_statement(
        self,
        statement_id: str,
        purchase_orders: Iterable[str],
        amounts: Mapping[Optional[str], int],
    ) -> None:
        """
        Register a settlement statement.

        `purchase_orders` lists the orders settled by this statement; each
        order will be assigned to exactly one physical line. `amounts`
        maps each supplier (use ``None`` for explicit JSON ``null``
        suppliers) to the total amount to settle for that supplier. Every
        purchase order may appear on at most one statement.

        The statement takes effect with the next :py:meth:`settle` batch.
        """
        if statement_id in self._statements:
            raise ValueError(f"duplicate statement id: {statement_id!r}")
        orders = tuple(purchase_orders)
        if len(set(orders)) != len(orders):
            raise ValueError("duplicate purchase order within statement")
        for po in orders:
            if po in self._po_to_statement:
                raise ValueError(
                    f"purchase order {po!r} already appears on statement "
                    f"{self._po_to_statement[po]!r}"
                )
        amounts_dict = dict(amounts)
        for supplier, amount in amounts_dict.items():
            if supplier is not None and not isinstance(supplier, str):
                raise ValueError("supplier keys must be strings or None")
            if not isinstance(amount, int) or isinstance(amount, bool):
                raise ValueError("amounts must be integers")
        statement = _Statement(statement_id, orders, amounts_dict)
        self._statements[statement_id] = statement
        for po in orders:
            self._po_to_statement[po] = statement_id
            for line in self._lines_by_po.get(po, ()):
                self._line_statements.setdefault(line.lineno, set()).add(
                    statement_id
                )
        self._dirty.add(statement_id)

    def add_voucher(
        self, voucher_id: str, field: str, lines: Iterable[int]
    ) -> bool:
        """
        Register a voucher attesting `field` for the given physical lines.

        `field` must be ``"supplier"`` or ``"amount"``. Re-sending a live
        voucher with the same id and content counts as a single copy and
        is ignored. A voucher id that has been revoked can never be
        re-activated; re-signing requires a new id.

        :return: ``True`` if the voucher was newly registered.
        """
        if field not in _VOUCHER_FIELDS:
            raise ValueError(f"invalid voucher field: {field!r}")
        content = frozenset(lines)
        if voucher_id in self._revoked_voucher_ids:
            return False
        existing = self._vouchers.get(voucher_id)
        if existing is not None:
            if existing.field == field and existing.lines == content:
                return False
            raise ValueError(
                f"voucher id {voucher_id!r} re-used with different content"
            )
        voucher = _Voucher(voucher_id, field, content)
        self._vouchers[voucher_id] = voucher
        self._dirty.update(self._statements_touching(voucher))
        return True

    def revoke_voucher(self, voucher_id: str) -> bool:
        """
        Revoke a voucher.

        The voucher id is tombstoned: a later (re-)delivery of the
        original voucher under the same id is ignored.

        :return: ``True`` if a live voucher was revoked.
        """
        self._revoked_voucher_ids.add(voucher_id)
        voucher = self._vouchers.pop(voucher_id, None)
        if voucher is None:
            return False
        self._dirty.update(self._statements_touching(voucher))
        return True

    def _statements_touching(self, voucher: _Voucher) -> Set[str]:
        affected: Set[str] = set()
        for lineno in voucher.lines:
            affected.update(self._line_statements.get(lineno, ()))
        return affected

    # -- settlement -----------------------------------------------------

    def settle(self) -> SettlementBatch:
        """
        Re-check the regions affected since the previous batch.

        Only statements whose region contains newly arrived statements or
        changed vouchers are recomputed; the original file is never
        re-read. The payable / pending / frozen changes of this round are
        returned as a single batch.
        """
        if not self._dirty:
            return SettlementBatch((), ())
        changes: List[Change] = []
        frozen_regions: List[FrozenRegion] = []
        for component in self._components():
            if component.isdisjoint(self._dirty):
                continue
            statements = [self._statements[sid] for sid in sorted(component)]
            solver = _ComponentSolver(self, statements)
            region = solver.solve()
            if region is not None:
                frozen_regions.append(region)
            for statement in statements:
                for po in statement.purchase_orders:
                    disposition = solver.disposition(
                        statement.statement_id, po, region is not None
                    )
                    change = self._update_disposition(
                        statement.statement_id, po, disposition
                    )
                    if change is not None:
                        changes.append(change)
        self._dirty = set()
        return SettlementBatch(tuple(changes), tuple(frozen_regions))

    def _update_disposition(
        self, statement_id: str, po: str, disposition: _Disposition
    ) -> Optional[Change]:
        key = (statement_id, po)
        if self._dispositions.get(key) == disposition:
            return None
        self._dispositions[key] = disposition
        change_type, line = disposition
        return Change(statement_id, po, change_type, line)

    def _components(self) -> List[Set[str]]:
        """
        Connected groups of statements linked by shared live vouchers.
        """
        voucher_users: Dict[str, Set[str]] = {}
        for voucher in self._vouchers.values():
            users = self._statements_touching(voucher)
            if users:
                voucher_users[voucher.voucher_id] = users
        components: List[Set[str]] = []
        seen: Set[str] = set()
        for sid in self._statements:
            if sid in seen:
                continue
            component = {sid}
            seen.add(sid)
            queue = [sid]
            while queue:
                current = queue.pop()
                for users in voucher_users.values():
                    if current not in users:
                        continue
                    for other in users:
                        if other not in seen:
                            seen.add(other)
                            component.add(other)
                            queue.append(other)
            components.append(component)
        return components

    # -- queries --------------------------------------------------------

    def payable(self, supplier: Any = ANY_SUPPLIER) -> Tuple[PayableLine, ...]:
        """
        Currently payable detail lines, optionally filtered by supplier.

        Pass ``None`` to query lines whose supplier is an explicit JSON
        ``null``; omit the argument to list all suppliers. Each result
        carries the physical line number of the original file.
        """
        self._ensure_settled()
        lines = []
        for (change_type, line) in self._dispositions.values():
            if change_type is not ChangeType.PAYABLE:
                continue
            assert line is not None
            if supplier is ANY_SUPPLIER or line.supplier == supplier:
                lines.append(line)
        return tuple(sorted(lines, key=lambda line: line.lineno))

    def statement_status(self, statement_id: str) -> Dict[str, ChangeType]:
        """
        Current disposition of each purchase order of a statement.
        """
        self._ensure_settled()
        if statement_id not in self._statements:
            raise KeyError(statement_id)
        return {
            po: self._dispositions[(statement_id, po)][0]
            for po in self._statements[statement_id].purchase_orders
        }

    def _ensure_settled(self) -> None:
        if self._dirty:
            raise RuntimeError(
                "unsettled statement or voucher changes; call .settle() first"
            )


class _ComponentSolver:
    """
    Solver for one connected region of statements.

    Determines, per purchase order, whether every ledger-consistent
    payment arrangement assigns the same physical line, using targeted
    existence checks instead of enumerating all arrangements.
    """

    def __init__(
        self, recon: Reconciliation, statements: List[_Statement]
    ) -> None:
        self._recon = recon
        self._statements = statements
        linenos: Set[int] = set()
        for statement in statements:
            for po in statement.purchase_orders:
                for line in recon._lines_by_po.get(po, ()):
                    linenos.add(line.lineno)
        self._vids_by_line_field: Dict[Tuple[int, str], Set[str]] = {}
        for voucher in recon._vouchers.values():
            for lineno in voucher.lines:
                if lineno in linenos:
                    key = (lineno, voucher.field)
                    self._vids_by_line_field.setdefault(key, set()).add(
                        voucher.voucher_id
                    )
        self._options: Dict[Tuple[str, str], List[_Option]] = {}
        self._statement_vids: Dict[str, Set[str]] = {}
        for statement in statements:
            vids: Set[str] = set()
            for po in statement.purchase_orders:
                options = []
                for line in recon._lines_by_po.get(po, ()):
                    if line.supplier not in statement.amounts:
                        continue
                    amount_vids = self._vids(line.lineno, AMOUNT)
                    supplier_vids = self._vids(line.lineno, SUPPLIER)
                    if not amount_vids or not supplier_vids:
                        continue
                    vids.update(amount_vids)
                    vids.update(supplier_vids)
                    options.append(
                        _Option(
                            line.lineno,
                            line.supplier,
                            line.amount,
                            tuple(sorted(amount_vids)),
                            tuple(sorted(supplier_vids)),
                        )
                    )
                self._options[(statement.statement_id, po)] = options
            self._statement_vids[statement.statement_id] = vids
        self._solved: Dict[Tuple[str, str], _Disposition] = {}

    def _vids(self, lineno: int, field: str) -> Set[str]:
        return self._vids_by_line_field.get((lineno, field), set())

    # -- search ----------------------------------------------------------

    def _statement_arrangements(
        self,
        statement: _Statement,
        constraints: Mapping[Tuple[str, str], _Predicate],
        used_vouchers: FrozenSet[str],
    ) -> Iterator[Dict[str, _Choice]]:
        """
        Generate the statement's local arrangements: one vouched line per
        purchase order, matching the per-supplier amounts exactly.
        """
        sid = statement.statement_id
        orders = statement.purchase_orders
        remaining = dict(statement.amounts)
        assignment: Dict[str, _Choice] = {}
        local_vouchers: Set[str] = set()

        def rec(index: int) -> Iterator[Dict[str, _Choice]]:
            if index == len(orders):
                if all(amount == 0 for amount in remaining.values()):
                    yield dict(assignment)
                return
            po = orders[index]
            predicate = constraints.get((sid, po))
            for option in self._options[(sid, po)]:
                # option.supplier is guaranteed to be a key of remaining.
                if remaining[option.supplier] < option.amount:
                    continue
                for amount_vid in option.amount_vouchers:
                    if amount_vid in used_vouchers or amount_vid in local_vouchers:
                        continue
                    for supplier_vid in option.supplier_vouchers:
                        if (
                            supplier_vid in used_vouchers
                            or supplier_vid in local_vouchers
                            or supplier_vid == amount_vid
                        ):
                            continue
                        choice = _Choice(option.lineno, amount_vid, supplier_vid)
                        if predicate is not None and not predicate(choice):
                            continue
                        remaining[option.supplier] -= option.amount
                        local_vouchers.add(amount_vid)
                        local_vouchers.add(supplier_vid)
                        assignment[po] = choice
                        yield from rec(index + 1)
                        del assignment[po]
                        local_vouchers.discard(amount_vid)
                        local_vouchers.discard(supplier_vid)
                        remaining[option.supplier] += option.amount

        return rec(0)

    def _find_solution(
        self, constraints: Mapping[Tuple[str, str], _Predicate] = {}
    ) -> Optional[Dict[str, Dict[str, _Choice]]]:
        """
        Find one region-wide payment arrangement honouring `constraints`,
        or prove that none exists. Stops at the first solution.
        """
        statements = self._statements
        assignment: Dict[str, Dict[str, _Choice]] = {}
        used_vouchers: Set[str] = set()

        def rec(index: int) -> Optional[Dict[str, Dict[str, _Choice]]]:
            if index == len(statements):
                return {sid: dict(pos) for sid, pos in assignment.items()}
            statement = statements[index]
            for arrangement in self._statement_arrangements(
                statement, constraints, frozenset(used_vouchers)
            ):
                vids = {
                    vid
                    for choice in arrangement.values()
                    for vid in (choice.amount_voucher, choice.supplier_voucher)
                }
                assignment[statement.statement_id] = arrangement
                used_vouchers.update(vids)
                result = rec(index + 1)
                if result is not None:
                    return result
                used_vouchers.difference_update(vids)
                del assignment[statement.statement_id]
            return None

        return rec(0)

    # -- solving ----------------------------------------------------------

    def solve(self) -> Optional[FrozenRegion]:
        """
        Solve the region. Returns a :py:class:`FrozenRegion` if no
        ledger-consistent payment arrangement exists, else ``None``.
        """
        witness = self._find_solution()
        if witness is None:
            return self._frozen_region()
        for statement in self._statements:
            sid = statement.statement_id
            for po in statement.purchase_orders:
                self._solved[(sid, po)] = self._solve_order(
                    statement, po, witness[sid][po]
                )
        return None

    def _solve_order(
        self, statement: _Statement, po: str, witness: _Choice
    ) -> _Disposition:
        sid = statement.statement_id
        seen_lines = {witness.lineno}
        for option in self._options[(sid, po)]:
            if option.lineno in seen_lines:
                continue
            seen_lines.add(option.lineno)
            lineno = option.lineno
            if self._find_solution(
                {(sid, po): lambda choice, lineno=lineno: choice.lineno == lineno}
            ):
                # A second physical line is possible: needs manual review.
                return (ChangeType.PENDING, None)
        # The physical line is unique across all arrangements; collect
        # every voucher that can actually support it.
        option = next(
            option
            for option in self._options[(sid, po)]
            if option.lineno == witness.lineno
        )
        uses: List[VoucherUse] = []
        fields = (
            (AMOUNT, witness.amount_voucher, option.amount_vouchers),
            (SUPPLIER, witness.supplier_voucher, option.supplier_vouchers),
        )
        for field, witness_vid, vids in fields:
            for vid in vids:
                if vid == witness_vid or self._find_solution(
                    {
                        (sid, po): self._voucher_predicate(
                            witness.lineno, field, vid
                        )
                    }
                ):
                    uses.append(VoucherUse(field, vid))
        line = self._recon._lines_by_no[witness.lineno]
        payable = PayableLine(
            sid,
            po,
            witness.lineno,
            line.supplier,
            line.amount,
            tuple(sorted(uses, key=lambda use: (use.field, use.voucher_id))),
        )
        return (ChangeType.PAYABLE, payable)

    @staticmethod
    def _voucher_predicate(lineno: int, field: str, vid: str) -> _Predicate:
        def predicate(choice: _Choice) -> bool:
            if choice.lineno != lineno:
                return False
            if field == AMOUNT:
                return choice.amount_voucher == vid
            return choice.supplier_voucher == vid

        return predicate

    def disposition(
        self, statement_id: str, po: str, frozen: bool
    ) -> _Disposition:
        if frozen:
            return (ChangeType.FROZEN, None)
        return self._solved[(statement_id, po)]

    def _frozen_region(self) -> FrozenRegion:
        problems: List[FrozenProblem] = []
        for statement in self._statements:
            sid = statement.statement_id
            for po in statement.purchase_orders:
                lines = self._recon._lines_by_po.get(po, ())
                missing: List[Tuple[int, str]] = []
                eligible = False
                for line in lines:
                    if line.supplier not in statement.amounts:
                        continue
                    for field in (AMOUNT, SUPPLIER):
                        if not self._vids(line.lineno, field):
                            missing.append((line.lineno, field))
                        elif field == SUPPLIER and self._vids(
                            line.lineno, AMOUNT
                        ):
                            eligible = True
                if not lines:
                    detail = "no matching detail line in the file"
                elif not eligible:
                    detail = "missing vouchers for every candidate line"
                else:
                    detail = (
                        "no ledger-consistent arrangement "
                        "(amount mismatch or voucher conflict)"
                    )
                problems.append(
                    FrozenProblem(sid, po, tuple(missing), detail)
                )
        vid_count: Dict[str, int] = {}
        for vids in self._statement_vids.values():
            for vid in vids:
                vid_count[vid] = vid_count.get(vid, 0) + 1
        contended = tuple(sorted(vid for vid, n in vid_count.items() if n > 1))
        return FrozenRegion(
            tuple(sorted(s.statement_id for s in self._statements)),
            tuple(
                po
                for s in self._statements
                for po in sorted(s.purchase_orders)
            ),
            tuple(problems),
            contended,
        )
