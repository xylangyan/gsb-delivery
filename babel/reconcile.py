"""
babel.reconcile
~~~~~~~~~~~~~~~

Batch reconciliation of legacy compact-number displays against exact counts.

Inventory ledgers used to record per-branch counts through
`babel.numbers.format_compact_decimal` (rounded, compact displays such as
``2K`` or ``21 милион``).  This module migrates those ledgers to exact
integer counts.  Given, for every row of a ledger, the originally displayed
string and optional integer bounds, a list of candidate legacy display
settings (locale, compact format type, fraction digits and rounding mode,
optionally differing per branch), and paper subtotals referencing rows by
key, :func:`reconcile_ledger` determines which single candidate setting can
produce all displays with one consistent row-level count assignment that
also matches every subtotal.

All set computations are performed on interval/residue arithmetic over the
integers; individual integers inside a (possibly trillion-wide) range are
never formatted one by one.

:copyright: (c) 2013-2026 by the Babel Team.
:license: BSD, see LICENSE for more details.
"""

from __future__ import annotations

import decimal
import heapq
import math
import re
from collections.abc import Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction

from babel.core import Locale
from babel.numbers import (
    format_compact_decimal,
    get_decimal_symbol,
    get_group_symbol,
    parse_pattern,
)

__all__ = [
    'DEFAULT_UPPER_BOUND',
    'Bucket',
    'CountSet',
    'Failure',
    'FormatSpec',
    'LedgerRow',
    'ReconcileError',
    'Reconciliation',
    'Solution',
    'Subtotal',
    'format_count',
    'format_inverse',
    'reconcile_ledger',
]

#: Upper bound applied to rows that do not carry explicit bounds.
DEFAULT_UPPER_BOUND = 10**15 - 1

#: Cap for residue scans / enumerations before giving up with ReconcileError.
_MAX_SCAN = 1_000_000

_SUPPORTED_ROUNDINGS = frozenset(
    {
        decimal.ROUND_CEILING,
        decimal.ROUND_FLOOR,
        decimal.ROUND_UP,
        decimal.ROUND_DOWN,
        decimal.ROUND_HALF_UP,
        decimal.ROUND_HALF_DOWN,
        decimal.ROUND_HALF_EVEN,
    },
)


class ReconcileError(Exception):
    """Raised when a reconciliation query cannot be answered exactly."""


# ---------------------------------------------------------------------------
# CountSet: unions of interval + modular-constraint terms over the integers
# ---------------------------------------------------------------------------

# A constraint is a (modulus, complement, residues) triple meaning
#     x % modulus in residues        (complement=False)
#     x % modulus not in residues    (complement=True)
# A term is a (lo, hi, constraints) tuple meaning lo <= x <= hi and all
# constraints hold.  A CountSet is the union of its terms.

_Constraint = tuple[int, bool, frozenset]
_Term = tuple[int, int, tuple[_Constraint, ...]]


def _normalize_constraints(
    lo: int, hi: int, constraints: Iterable[_Constraint],
) -> tuple[_Constraint, ...] | None:
    """Merge constraints of a term; return None if the term is trivially empty."""
    merged: dict[int, list] = {}  # modulus -> [explicit set or None, exclusions]
    for modulus, complement, residues in constraints:
        if modulus <= 0:
            raise ReconcileError(f'invalid constraint modulus {modulus}')
        # A residue larger than hi can never be reached (x <= hi < modulus
        # implies x % modulus == x), so truncate the residue view.
        residues = frozenset(r for r in residues if r <= hi)
        if complement:
            if not residues:
                continue
            entry = merged.setdefault(modulus, [None, set()])
            entry[1] |= residues
            if len(entry[1]) >= modulus:
                return None  # every residue excluded
        else:
            if not residues:
                return None  # explicit empty set matches nothing
            entry = merged.setdefault(modulus, [None, set()])
            if entry[0] is None:
                entry[0] = set(residues)
            else:
                entry[0] &= residues
                if not entry[0]:
                    return None
    result = []
    for modulus in sorted(merged):
        explicit, exclusions = merged[modulus]
        if explicit is not None:
            explicit -= exclusions
            if not explicit:
                return None
            if modulus == 1:
                continue  # x % 1 == 0 always
            result.append((modulus, False, frozenset(explicit)))
        else:
            if modulus == 1:
                return None  # exclusions non-empty mod 1 excludes everything
            result.append((modulus, True, frozenset(exclusions)))
    # Cross-modulus explicit constraints may be jointly unsatisfiable.
    exps = [(m, r) for m, c, r in result if not c]
    for pos in range(len(exps)):
        m1, r1 = exps[pos]
        for m2, r2 in exps[pos + 1 :]:
            gcd = math.gcd(m1, m2)
            if gcd > 1 and not {v % gcd for v in r1} & {v % gcd for v in r2}:
                return None
    return tuple(result)


def _make_term(lo: int, hi: int, constraints: Iterable[_Constraint]) -> _Term | None:
    if lo > hi:
        return None
    normalized = _normalize_constraints(lo, hi, constraints)
    if normalized is None:
        return None
    return (lo, hi, normalized)


def _term_contains(term: _Term, value: int) -> bool:
    lo, hi, constraints = term
    if not lo <= value <= hi:
        return False
    for modulus, complement, residues in constraints:
        member = value % modulus in residues
        if member == complement:
            return False
    return True


def _term_intersect(a: _Term, b: _Term) -> _Term | None:
    return _make_term(max(a[0], b[0]), min(a[1], b[1]), a[2] + b[2])


def _term_affine(term: _Term, scale: int, offset: int) -> _Term | None:
    """Map term elements through ``x -> scale * x + offset`` (scale != 0)."""
    lo, hi, constraints = term
    nlo, nhi = scale * lo + offset, scale * hi + offset
    if nlo > nhi:
        nlo, nhi = nhi, nlo
    new_constraints = []
    if scale not in (1, -1):
        new_constraints.append((abs(scale), False, frozenset({offset % abs(scale)})))
    for modulus, complement, residues in constraints:
        new_modulus = abs(scale) * modulus
        mapped = frozenset((scale * r + offset) % new_modulus for r in residues)
        new_constraints.append((new_modulus, complement, mapped))
    return _make_term(nlo, nhi, new_constraints)


def _term_preimage_affine(term: _Term, scale: int, offset: int) -> _Term | None:
    """Compute ``{y : scale * y + offset is in term}`` (scale != 0)."""
    lo, hi, constraints = term
    bound_a = Fraction(lo - offset, scale)
    bound_b = Fraction(hi - offset, scale)
    ylo = math.ceil(min(bound_a, bound_b))
    yhi = math.floor(max(bound_a, bound_b))
    if ylo > yhi:
        return None
    new_constraints = []
    for modulus, complement, residues in constraints:
        gcd = math.gcd(abs(scale), modulus)
        new_modulus = modulus // gcd
        mapped = set()
        for residue in residues:
            if (residue - offset) % gcd != 0:
                continue  # unreachable from the affine image
            if new_modulus == 1:
                mapped.add(0)
                continue
            inv = pow(scale // gcd, -1, new_modulus)
            mapped.add(((residue - offset) // gcd * inv) % new_modulus)
        if complement:
            if new_modulus == 1 and mapped:
                return None  # every integer excluded
            if mapped:
                new_constraints.append((new_modulus, True, frozenset(mapped)))
        else:
            if not mapped:
                return None  # no reachable residue
            if new_modulus > 1:
                new_constraints.append((new_modulus, False, frozenset(mapped)))
    return _make_term(ylo, yhi, new_constraints)


def _simplify_terms(terms: Iterable[_Term]) -> tuple[_Term, ...]:
    """Merge single-residue-class terms sharing span and modulus, and merge
    adjacent intervals carrying identical constraints."""
    grouped: dict[tuple, set] = {}
    other = []
    for lo, hi, cons in terms:
        if len(cons) == 1 and not cons[0][1]:
            key = (lo, hi, cons[0][0])
            grouped.setdefault(key, set()).update(cons[0][2])
        else:
            other.append((lo, hi, cons))
    merged = [
        (lo, hi, ((modulus, False, frozenset(residues)),))
        for (lo, hi, modulus), residues in grouped.items()
    ]
    merged.extend(other)
    by_cons: dict[tuple, list] = {}
    for lo, hi, cons in merged:
        by_cons.setdefault(cons, []).append((lo, hi))
    out = []
    for cons, spans in by_cons.items():
        spans.sort()
        cur_lo, cur_hi = spans[0]
        for lo, hi in spans[1:]:
            if lo <= cur_hi + 1:
                cur_hi = max(cur_hi, hi)
            else:
                out.append((cur_lo, cur_hi, cons))
                cur_lo, cur_hi = lo, hi
        out.append((cur_lo, cur_hi, cons))
    return tuple(out)


def _term_bound(term: _Term, minimum: bool) -> int | None:
    """Smallest (or largest) element of a term, or None if empty."""
    lo, hi, constraints = term
    exps = [(m, r) for m, c, r in constraints if not c]
    cos = [(m, r) for m, c, r in constraints if c]
    # Merge explicit constraints via CRT.
    base_mod, base_residues = 1, {0}
    for modulus, residues in exps:
        if base_mod == 1:
            base_mod, base_residues = modulus, set(residues)
            continue
        gcd = math.gcd(base_mod, modulus)
        lcm = base_mod // gcd * modulus
        if lcm // base_mod * len(base_residues) > _MAX_SCAN:
            raise ReconcileError('modular constraint combination too large to decide')
        lifted = set()
        for residue in base_residues:
            for step in range(lcm // base_mod):
                candidate = residue + step * base_mod
                if candidate % modulus in residues:
                    lifted.add(candidate)
        if not lifted:
            return None
        base_mod, base_residues = lcm, lifted
    # Scan candidates in order.
    heap = []
    for residue in base_residues:
        if minimum:
            first = lo + (residue - lo) % base_mod
        else:
            first = hi - (hi - residue) % base_mod
        if lo <= first <= hi:
            heap.append((first if minimum else -first, residue))
    heapq.heapify(heap)
    scanned = 0
    while heap:
        value, residue = heapq.heappop(heap)
        if not minimum:
            value = -value
        if all((value % m) not in exclusions for m, exclusions in cos):
            return value
        scanned += 1
        if scanned > _MAX_SCAN:
            raise ReconcileError('modular constraint scan limit exceeded')
        nxt = value + base_mod if minimum else value - base_mod
        if lo <= nxt <= hi:
            heapq.heappush(heap, (nxt if minimum else -nxt, residue))
    return None


class CountSet:
    """An exact set of integers: a union of interval/residue terms.

    Supports membership tests, emptiness checks, extrema, intersection,
    affine images and affine preimages without enumerating its elements.

    >>> CountSet.interval(10, 20).intersect(CountSet.interval(15, 30)).minimum()
    15
    >>> 7 in CountSet.interval(10, 20)
    False
    """

    __slots__ = ('_terms',)

    def __init__(self, terms: Iterable[_Term] = ()) -> None:
        self._terms = tuple(t for t in terms if t is not None)

    @classmethod
    def empty(cls) -> CountSet:
        return cls(())

    @classmethod
    def interval(cls, lo: int, hi: int) -> CountSet:
        term = _make_term(lo, hi, ())
        return cls((term,) if term else ())

    @classmethod
    def point(cls, value: int) -> CountSet:
        return cls.interval(value, value)

    def __repr__(self) -> str:
        return f'<{type(self).__name__} terms={self._terms!r}>'

    def __contains__(self, value: object) -> bool:
        if not isinstance(value, int):
            return False
        return any(_term_contains(term, value) for term in self._terms)

    def __and__(self, other: CountSet) -> CountSet:
        return self.intersect(other)

    def __or__(self, other: CountSet) -> CountSet:
        return self.union(other)

    @property
    def terms(self) -> tuple[_Term, ...]:
        """The raw ``(lo, hi, constraints)`` terms, for introspection."""
        return self._terms

    def is_empty(self) -> bool:
        return all(_term_bound(term, True) is None for term in self._terms)

    def minimum(self) -> int:
        """Smallest element; raises `ValueError` if the set is empty."""
        best = None
        for term in self._terms:
            candidate = _term_bound(term, True)
            if candidate is not None and (best is None or candidate < best):
                best = candidate
        if best is None:
            raise ValueError('empty CountSet has no minimum')
        return best

    def maximum(self) -> int:
        """Largest element; raises `ValueError` if the set is empty."""
        best = None
        for term in self._terms:
            candidate = _term_bound(term, False)
            if candidate is not None and (best is None or candidate > best):
                best = candidate
        if best is None:
            raise ValueError('empty CountSet has no maximum')
        return best

    def is_singleton(self) -> bool:
        try:
            return self.minimum() == self.maximum()
        except ValueError:
            return False

    def singleton_value(self) -> int:
        """The single element; raises `ValueError` if not a singleton."""
        if not self.is_singleton():
            raise ValueError('CountSet is not a singleton')
        return self.minimum()

    def successor(self, value: int) -> int | None:
        """Smallest element strictly greater than ``value``, or None."""
        best = None
        for lo, hi, constraints in self._terms:
            if hi <= value:
                continue
            candidate = _term_bound((max(lo, value + 1), hi, constraints), True)
            if candidate is not None and (best is None or candidate < best):
                best = candidate
        return best

    def union(self, other: CountSet) -> CountSet:
        return CountSet(self._terms + other._terms)

    def intersect(self, other: CountSet) -> CountSet:
        terms = []
        for a in self._terms:
            for b in other._terms:
                term = _term_intersect(a, b)
                if term is not None:
                    terms.append(term)
        return CountSet(terms)

    def affine(self, scale: int, offset: int) -> CountSet:
        """Image under ``x -> scale * x + offset`` (nonzero integer scale)."""
        if scale == 0:
            raise ValueError('scale must be nonzero')
        terms = []
        for term in self._terms:
            mapped = _term_affine(term, scale, offset)
            if mapped is not None:
                terms.append(mapped)
        return CountSet(terms)

    def preimage_affine(self, scale: int, offset: int) -> CountSet:
        """Preimage ``{y : scale * y + offset in self}`` (nonzero integer scale)."""
        if scale == 0:
            raise ValueError('scale must be nonzero')
        terms = []
        for term in self._terms:
            mapped = _term_preimage_affine(term, scale, offset)
            if mapped is not None:
                terms.append(mapped)
        return CountSet(terms)

    def shift(self, offset: int) -> CountSet:
        return self.affine(1, offset)


# ---------------------------------------------------------------------------
# Format specifications and forward formatting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FormatSpec:
    """One legacy (or new-table) compact display setting.

    :param locale: locale identifier or `Locale` used for formatting.
    :param format_type: compact format type, ``"short"`` or ``"long"``.
    :param fraction_digits: digits kept after the decimal point when scaling.
    :param rounding: one of the ``decimal.ROUND_*`` constants used when
                     scaling to the compact magnitude.
    :param numbering_system: numbering system used for symbols.
    :param precision: decimal context precision assumed while formatting.
    """

    locale: str | Locale
    format_type: str = 'short'
    fraction_digits: int = 0
    rounding: str = decimal.ROUND_HALF_EVEN
    numbering_system: str = 'latn'
    precision: int = 28

    def __post_init__(self) -> None:
        if self.rounding not in _SUPPORTED_ROUNDINGS:
            raise ReconcileError(f'unsupported rounding mode {self.rounding!r}')
        if self.fraction_digits < 0:
            raise ReconcileError('fraction_digits must be non-negative')
        if self.precision < 1:
            raise ReconcileError('precision must be positive')

    def format(self, count: int) -> str:
        """Format a count with this specification (see `format_count`)."""
        return format_count(count, self)

    def inverse(self, display: str, lower: int = 0, upper: int | None = None) -> CountSet:
        """Counts that display as ``display`` (see `format_inverse`)."""
        return format_inverse(self, display, lower, upper)


def format_count(count: int, spec: FormatSpec) -> str:
    """Format an integer count with a `FormatSpec`.

    >>> spec = FormatSpec(locale='en_US', rounding='ROUND_HALF_UP')
    >>> format_count(2500, spec)
    '3K'
    """
    if count < 0:
        raise ReconcileError('negative counts are not supported')
    with decimal.localcontext() as ctx:
        ctx.prec = spec.precision
        return format_compact_decimal(
            decimal.Decimal(count),
            format_type=spec.format_type,
            locale=spec.locale,
            fraction_digits=spec.fraction_digits,
            numbering_system=spec.numbering_system,
            rounding_mode=spec.rounding,
        )


# ---------------------------------------------------------------------------
# Rounding bands: exact preimages of the scaled rounding step
# ---------------------------------------------------------------------------


def _quantum(fraction_digits: int) -> decimal.Decimal:
    return decimal.Decimal(1).scaleb(-fraction_digits)


def _rounding_band(
    k: decimal.Decimal,
    fraction_digits: int,
    rounding: str,
) -> tuple[decimal.Decimal, bool, decimal.Decimal, bool]:
    """Scaled values x with ``round_mode(x, fraction_digits) == k``.

    Returns ``(lo, lo_inclusive, hi, hi_inclusive)``; ``k`` must be a
    multiple of the rounding quantum.
    """
    q = _quantum(fraction_digits)
    half = q / 2
    if rounding == decimal.ROUND_HALF_EVEN:
        even = int(k.scaleb(fraction_digits)) % 2 == 0
        return k - half, even, k + half, even
    if rounding == decimal.ROUND_HALF_UP:
        return k - half, True, k + half, False
    if rounding == decimal.ROUND_HALF_DOWN:
        return k - half, False, k + half, True
    if rounding in (decimal.ROUND_DOWN, decimal.ROUND_FLOOR):
        return k, True, k + q, False
    if rounding in (decimal.ROUND_UP, decimal.ROUND_CEILING):
        return k - q, False, k, True
    raise ReconcileError(f'unsupported rounding mode {rounding!r}')


def _band_integers(
    k: decimal.Decimal,
    fraction_digits: int,
    rounding: str,
    divisor: int,
) -> tuple[int, int]:
    """Integer counts n with ``round_mode(n / divisor) == k``."""
    lo, lo_incl, hi, hi_incl = _rounding_band(k, fraction_digits, rounding)
    nlo = lo * divisor
    nhi = hi * divisor
    lo_n = math.ceil(nlo) if lo_incl else math.floor(nlo) + 1
    hi_n = math.floor(nhi) if hi_incl else math.ceil(nhi) - 1
    return lo_n, hi_n


def _bump_threshold(
    k: decimal.Decimal, fraction_digits: int, rounding: str, divisor: int,
) -> int:
    """Smallest integer n with ``round_mode(n / divisor) >= k``."""
    lo, lo_incl, _, _ = _rounding_band(k, fraction_digits, rounding)
    threshold = lo * divisor
    return math.ceil(threshold) if lo_incl else math.floor(threshold) + 1


# ---------------------------------------------------------------------------
# Plural category preimages over scaled remainders
# ---------------------------------------------------------------------------

_QUOTE_RE = re.compile(r"'([^']*)'")


def _unquote(text: str) -> str:
    return _QUOTE_RE.sub(lambda m: m.group(1) or "'", text)


def _negate_ast(ast):
    """Push a negation down to the relation leaves (De Morgan)."""
    op, args = ast
    if op == 'and':
        return ('or', (_negate_ast(args[0]), _negate_ast(args[1])))
    if op == 'or':
        return ('and', (_negate_ast(args[0]), _negate_ast(args[1])))
    if op == 'not':
        return args[0]
    if op == 'is':
        return ('isnot', args)
    if op == 'isnot':
        return ('is', args)
    if op == 'relation':
        return ('not', (ast,))
    raise ReconcileError(f'unsupported plural rule construct {op!r}')


def _tz_set(j: int, d: int) -> CountSet:
    """Remainders in [0, 10**d) whose trailing-zero count is exactly j."""
    residues = frozenset(u * 10**j for u in range(1, 10))
    term = _make_term(0, 10**d - 1, ((10 ** (j + 1), False, residues),))
    return CountSet((term,) if term else ())


class _PluralAnalyzer:
    """Computes, for one locale, which scaled remainders select which plural
    category, as `CountSet` unions over ``[0, 10**d)``.

    A scaled value is ``count / 10**d``; for a fixed integer part ``i`` every
    CLDR operand (n, i, v, w, f, t) is a residue-class function of the
    remainder ``r = count % 10**d``, so each plural rule condition evaluates
    to an exact set of remainders without enumerating them.
    """

    def __init__(self, locale: Locale) -> None:
        self.locale = locale
        self.rule = locale.plural_form
        self._cache: dict[tuple[int, int, int], dict[str, CountSet]] = {}

    def categories(self, i_value: int, d: int) -> dict[str, CountSet]:
        """Map each plural category to its remainder set for ``i, d``."""
        key = (i_value, d, decimal.getcontext().prec)
        if key in self._cache:
            return self._cache[key]
        domain = CountSet.interval(0, 10**d - 1)
        result: dict[str, CountSet] = {}
        negated_previous: list[CountSet] = []
        for tag, ast in self.rule.abstract:
            cond = self._eval_set(ast, i_value, d)
            matched = cond
            for negated in negated_previous:
                matched = matched.intersect(negated)
            if not matched.is_empty():
                result[tag] = matched if tag not in result else result[tag].union(matched)
            negated_previous.append(self._eval_set(_negate_ast(ast), i_value, d))
        # The implicit "other" fallback covers everything not matched above.
        other = domain
        for negated in negated_previous:
            other = other.intersect(negated)
        if not other.is_empty():
            result['other'] = other if 'other' not in result else result['other'].union(other)
        result = {
            tag: CountSet(_simplify_terms(count_set.terms))
            for tag, count_set in result.items()
        }
        self._cache[key] = result
        return result

    # -- rule condition -> remainder CountSet -------------------------------

    def _eval_set(self, ast, i_value: int, d: int) -> CountSet:
        op, args = ast
        if op == 'and':
            return self._eval_set(args[0], i_value, d).intersect(
                self._eval_set(args[1], i_value, d),
            )
        if op == 'or':
            return self._eval_set(args[0], i_value, d).union(
                self._eval_set(args[1], i_value, d),
            )
        if op == 'not':
            child = args[0]
            if child[0] == 'relation':
                method, expr, range_list = child[1]
                ranges = tuple((a[1][0], b[1][0]) for a, b in range_list[1])
                return self._atom_set(expr, ranges, i_value, d, negated=True)
            return self._eval_set(_negate_ast(child), i_value, d)
        if op in ('is', 'isnot'):
            value = args[1][1][0]
            return self._atom_set(
                args[0], ((value, value),), i_value, d, negated=(op == 'isnot'),
            )
        if op == 'relation':
            method, expr, range_list = args
            ranges = tuple((a[1][0], b[1][0]) for a, b in range_list[1])
            return self._atom_set(expr, ranges, i_value, d, negated=False)
        raise ReconcileError(f'unsupported plural rule construct {op!r}')

    def _atom_set(self, expr, ranges, i_value: int, d: int, negated: bool) -> CountSet:
        domain_hi = 10**d - 1
        domain = CountSet.interval(0, domain_hi)
        op = expr[0]
        if op == 'mod':
            name = expr[1][0][0]
            modulus = expr[1][1][1][0]
        else:
            name, modulus = op, None
        if name in ('c', 'e'):
            return self._const_atom(0, ranges, domain, negated)
        if name == 'i':
            value = i_value if modulus is None else i_value % modulus
            return self._const_atom(value, ranges, domain, negated)
        if name == 'n':
            # n (or n % m) is integral only when the remainder is zero.
            base = i_value if modulus is None else i_value % modulus
            hit = any(a <= base <= b for a, b in ranges)
            zero_piece = CountSet.point(0) if hit else CountSet.empty()
            if not negated:
                return zero_piece
            return CountSet.interval(1, domain_hi) if hit else domain
        if name in ('v', 'w'):
            values = set()
            for v in range(0, d + 1):
                probe = v if modulus is None else v % modulus
                if any(a <= probe <= b for a, b in ranges):
                    values.add(v)
            if negated:
                values = set(range(0, d + 1)) - values
            return self._v_atom(values, d)
        if name in ('f', 't'):
            if modulus is None:
                return self._bare_f_atom(ranges, d, negated)
            return self._mod_f_atom(ranges, modulus, d, negated)
        raise ReconcileError(f'unsupported plural operand {name!r}')

    @staticmethod
    def _const_atom(value, ranges, domain: CountSet, negated: bool) -> CountSet:
        hit = any(a <= value <= b for a, b in ranges)
        if hit == negated:
            return CountSet.empty()
        return domain

    @staticmethod
    def _v_atom(values, d: int) -> CountSet:
        if not values:
            return CountSet.empty()
        if values == set(range(0, d + 1)):
            return CountSet.interval(0, 10**d - 1)
        if values == set(range(1, d + 1)):
            return CountSet.interval(1, 10**d - 1)
        result = CountSet.empty()
        for v in values:
            if v == 0:
                result = result.union(CountSet.point(0))
            else:
                result = result.union(_tz_set(d - v, d))
        return result

    @staticmethod
    def _mod_f_atom(ranges, modulus: int, d: int, negated: bool) -> CountSet:
        p = len(str(modulus)) - 1
        if 10**p != modulus:
            raise ReconcileError(f'unsupported plural modulus {modulus}')
        residues = set()
        for a, b in ranges:
            if b - a + 1 >= modulus:
                residues = set(range(modulus))
                break
            residues.update(k % modulus for k in range(a, b + 1))
        if negated:
            # Complement of a union of residue classes: a single term of
            # complementary (exclusion) constraints stays compact.
            constraints = []
            for k in residues:
                if k == 0:
                    constraints.append((10**d, True, frozenset({0})))
                elif k % 10 == 0:
                    continue  # a stripped fraction never ends in zero
                else:
                    for j in range(d):
                        if k * 10**j >= 10**d:
                            break
                        constraints.append((10 ** (j + p), True, frozenset({k * 10**j})))
            term = _make_term(0, 10**d - 1, constraints)
            return CountSet((term,) if term else ())
        result = CountSet.empty()
        for k in residues:
            if k == 0:
                # f == 0 (mod 10**p) forces f == 0, i.e. remainder zero.
                result = result.union(CountSet.point(0))
            elif k % 10 == 0:
                continue  # a stripped fraction never ends in zero
            else:
                for j in range(d):
                    if k * 10**j >= 10**d:
                        break
                    term = _make_term(
                        0, 10**d - 1, ((10 ** (j + p), False, frozenset({k * 10**j})),),
                    )
                    if term is not None:
                        result = result.union(CountSet((term,)))
        return result

    @staticmethod
    def _bare_f_atom(ranges, d: int, negated: bool) -> CountSet:
        top = 10**d - 1
        if negated:
            complement = []
            cursor = 0
            for a, b in sorted(ranges):
                if a > cursor:
                    complement.append((cursor, a - 1))
                cursor = max(cursor, b + 1)
            if cursor <= top:
                complement.append((cursor, top))
            ranges = complement
        result = CountSet.empty()
        for a, b in ranges:
            if a == 0:
                result = result.union(CountSet.point(0))
            lo = max(a, 1)
            for j in range(d):
                term_lo, term_hi = 10**j * lo, min(10**j * b, top)
                if term_lo > term_hi:
                    continue
                tz = _tz_set(j, d)
                result = result.union(tz.intersect(CountSet.interval(term_lo, term_hi)))
        return result


_ANALYZERS: dict[str, _PluralAnalyzer] = {}


def _plural_analyzer(locale: Locale) -> _PluralAnalyzer:
    key = str(locale)
    if key not in _ANALYZERS:
        _ANALYZERS[key] = _PluralAnalyzer(locale)
    return _ANALYZERS[key]


def _resolve_pattern_key(
    compact_format, magnitude: int, category: str, scaled_is_one: bool,
) -> str:
    """Mirror the plural-form fallback chain of ``_get_compact_format``."""
    plural_form = category
    if plural_form not in compact_format:
        plural_form = 'other'
    if scaled_is_one and '1' in compact_format:
        plural_form = '1'
    if str(magnitude) not in compact_format[plural_form]:
        plural_form = 'other'
    return plural_form


def _split_zero_remainder(
    class_set: CountSet, i_value: int, d: int,
) -> Iterator[tuple[bool, CountSet]]:
    """Split a remainder set at ``r == 0`` when ``scaled == 1`` is possible.

    Yields ``(scaled_is_one, subset)`` pairs; the special ``"1"`` compact
    pattern only applies when the scaled value is exactly one.
    """
    if i_value == 1 and 0 in class_set:
        yield True, CountSet.point(0)
        rest = class_set.intersect(CountSet.interval(1, 10**d - 1))
        if not rest.is_empty():
            yield False, rest
    else:
        yield False, class_set


# ---------------------------------------------------------------------------
# Display string parsing
# ---------------------------------------------------------------------------


def _parse_number(text: str, locale: Locale, numbering_system: str) -> decimal.Decimal | None:
    """Parse the numeric part of a formatted display back to a Decimal."""
    group = get_group_symbol(locale, numbering_system=numbering_system)
    decimal_symbol = get_decimal_symbol(locale, numbering_system=numbering_system)
    if group:
        text = text.replace(group, '')
    if decimal_symbol != '.':
        text = text.replace(decimal_symbol, '.')
    if not re.fullmatch(r'\d+(\.\d+)?', text):
        return None
    return decimal.Decimal(text)


# ---------------------------------------------------------------------------
# Inverse formatting
# ---------------------------------------------------------------------------


def _magnitude_table(compact_format) -> list[int]:
    return sorted((int(m) for m in compact_format['other']), reverse=True)


def format_inverse(
    spec: FormatSpec,
    display: str,
    lower: int = 0,
    upper: int | None = None,
) -> CountSet:
    """Compute exactly which integer counts format to ``display`` under ``spec``.

    The result is a `CountSet` over ``[lower, upper]`` (defaults:
    ``0``..``DEFAULT_UPPER_BOUND``); membership tests on it are exact even
    when the set has gaps, and no integer in the range is formatted
    individually.

    >>> spec = FormatSpec(locale='en_US', rounding='ROUND_HALF_UP')
    >>> inv = format_inverse(spec, '1M', 999499, 1000000)
    >>> inv.minimum()
    999500
    >>> 999499 in inv
    False
    """
    if upper is None:
        upper = DEFAULT_UPPER_BOUND
    lower = max(0, lower)
    if lower > upper:
        return CountSet.empty()
    locale = Locale.parse(spec.locale)
    try:
        compact_format = locale.compact_decimal_formats[spec.format_type]
    except KeyError:
        raise ReconcileError(f'unknown compact format type {spec.format_type!r}') from None
    analyzer = _plural_analyzer(locale)
    magnitudes = _magnitude_table(compact_format)
    terms: list[_Term] = []
    with decimal.localcontext() as ctx:
        ctx.prec = spec.precision
        _inverse_fallback(spec, locale, magnitudes, display, lower, upper, terms)
        _inverse_magnitudes(
            spec, locale, compact_format, magnitudes, analyzer, display, lower, upper, terms,
        )
    return CountSet(_simplify_terms(terms))


def _inverse_fallback(spec, locale, magnitudes, display, lower, upper, terms) -> None:
    """Counts below the smallest compact magnitude use the plain decimal format."""
    hi = min(upper, magnitudes[-1] - 1) if magnitudes else upper
    if lower > hi:
        return
    candidate = _parse_number(display, locale, spec.numbering_system)
    if candidate is None or candidate != candidate.to_integral_value():
        return
    candidate = int(candidate)
    if lower <= candidate <= hi and format_count(candidate, spec) == display:
        terms.append((candidate, candidate, ()))


def _inverse_magnitudes(
    spec, locale, compact_format, magnitudes, analyzer, display, lower, upper, terms,
) -> None:
    quantum = _quantum(spec.fraction_digits)
    for index, magnitude in enumerate(magnitudes):
        next_magnitude = magnitudes[index - 1] if index > 0 else None
        seg_lo = max(lower, magnitude)
        seg_hi = min(upper, next_magnitude - 1) if next_magnitude is not None else upper
        if seg_lo > seg_hi:
            continue
        other_pattern = parse_pattern(compact_format['other'][str(magnitude)])
        if other_pattern.pattern == '0':
            candidate = _parse_number(display, locale, spec.numbering_system)
            if candidate is not None and candidate == candidate.to_integral_value():
                candidate = int(candidate)
                if seg_lo <= candidate <= seg_hi and format_count(candidate, spec) == display:
                    terms.append((candidate, candidate, ()))
            continue
        zeros = other_pattern.pattern.count('0')
        divisor = magnitude // (10 ** (zeros - 1))
        d = len(str(divisor)) - 1
        # Counts whose rounded scaled value carries into the next magnitude
        # display exactly like the next magnitude itself.
        normal_hi = seg_hi
        if next_magnitude is not None:
            bump_k = decimal.Decimal(next_magnitude) / divisor
            n_bump = _bump_threshold(bump_k, spec.fraction_digits, spec.rounding, divisor)
            bump_lo, bump_hi = max(n_bump, seg_lo), seg_hi
            if bump_lo <= bump_hi and format_count(next_magnitude, spec) == display:
                terms.append((bump_lo, bump_hi, ()))
            normal_hi = min(seg_hi, n_bump - 1)
        # Regular paths: parse the display against each available pattern.
        patterns = {
            key: parse_pattern(compact_format[key][str(magnitude)])
            for key in compact_format
            if str(magnitude) in compact_format[key]
        }
        uniform = len({pattern.pattern for pattern in patterns.values()}) == 1
        for key, pattern in patterns.items():
            prefix = _unquote(pattern.prefix[0])
            suffix = _unquote(pattern.suffix[0])
            if '0' not in pattern.pattern and '#' not in pattern.pattern:
                # Fixed-text pattern (e.g. fr "mille"): every count routed to
                # this pattern renders exactly the affix text.
                if display != prefix + suffix:
                    continue
                _extend_plural_pieces(
                    terms,
                    analyzer,
                    compact_format,
                    magnitude,
                    key,
                    seg_lo,
                    normal_hi,
                    divisor,
                    d,
                )
                continue
            if not (display.startswith(prefix) and display.endswith(suffix)):
                continue
            if len(display) < len(prefix) + len(suffix) + 1:
                continue
            number_text = display[len(prefix) : len(display) - len(suffix) if suffix else None]
            k = _parse_number(number_text, locale, spec.numbering_system)
            if k is None:
                continue
            try:
                if k != k.quantize(quantum):
                    continue  # not reachable with this many fraction digits
            except decimal.InvalidOperation:
                continue
            if next_magnitude is not None and k * divisor >= next_magnitude:
                continue  # handled by the bump path
            band_lo, band_hi = _band_integers(k, spec.fraction_digits, spec.rounding, divisor)
            band_lo = max(band_lo, seg_lo)
            band_hi = min(band_hi, seg_hi)
            if band_lo > band_hi:
                continue
            if uniform:
                # Every plural category renders identically here.
                terms.append((band_lo, band_hi, ()))
                break
            _extend_plural_pieces(
                terms,
                analyzer,
                compact_format,
                magnitude,
                key,
                band_lo,
                band_hi,
                divisor,
                d,
            )


def _extend_plural_pieces(
    terms: list,
    analyzer: _PluralAnalyzer,
    compact_format,
    magnitude: int,
    key: str,
    band_lo: int,
    band_hi: int,
    divisor: int,
    d: int,
) -> None:
    """Add the counts in ``[band_lo, band_hi]`` routed to pattern ``key``."""
    if band_lo > band_hi:
        return
    for i_value in range(band_lo // divisor, band_hi // divisor + 1):
        sub_lo = max(band_lo, i_value * divisor)
        sub_hi = min(band_hi, (i_value + 1) * divisor - 1)
        for category, class_set in analyzer.categories(i_value, d).items():
            for scaled_is_one, piece_set in _split_zero_remainder(class_set, i_value, d):
                effective = _resolve_pattern_key(
                    compact_format,
                    magnitude,
                    category,
                    scaled_is_one=scaled_is_one,
                )
                if effective != key:
                    continue
                shifted = piece_set.shift(i_value * divisor)
                piece = shifted.intersect(CountSet.interval(sub_lo, sub_hi))
                terms.extend(piece.terms)


# ---------------------------------------------------------------------------
# Display decomposition (used for merge-bucket queries)
# ---------------------------------------------------------------------------


def _decompose_displays(spec: FormatSpec, counts: CountSet) -> dict[str, CountSet]:
    """Partition ``counts`` by the display each count produces under ``spec``."""
    result: dict[str, CountSet] = {}

    def add(display: str, subset: CountSet) -> None:
        subset = subset.intersect(counts)
        if subset.is_empty():
            return
        result[display] = result[display].union(subset) if display in result else subset

    lo, hi = counts.minimum(), counts.maximum()
    locale = Locale.parse(spec.locale)
    try:
        compact_format = locale.compact_decimal_formats[spec.format_type]
    except KeyError:
        raise ReconcileError(f'unknown compact format type {spec.format_type!r}') from None
    analyzer = _plural_analyzer(locale)
    magnitudes = _magnitude_table(compact_format)
    with decimal.localcontext() as ctx:
        ctx.prec = spec.precision
        # Plain decimal fallback range.
        fb_hi = min(hi, magnitudes[-1] - 1) if magnitudes else hi
        if lo <= fb_hi:
            _decompose_iterated(spec, counts, lo, fb_hi, add)
        for index, magnitude in enumerate(magnitudes):
            next_magnitude = magnitudes[index - 1] if index > 0 else None
            seg_lo = max(lo, magnitude)
            seg_hi = min(hi, next_magnitude - 1) if next_magnitude is not None else hi
            if seg_lo > seg_hi:
                continue
            other_pattern = parse_pattern(compact_format['other'][str(magnitude)])
            if other_pattern.pattern == '0':
                _decompose_iterated(spec, counts, seg_lo, seg_hi, add)
                continue
            zeros = other_pattern.pattern.count('0')
            divisor = magnitude // (10 ** (zeros - 1))
            d = len(str(divisor)) - 1
            normal_hi = seg_hi
            if next_magnitude is not None:
                bump_k = decimal.Decimal(next_magnitude) / divisor
                n_bump = _bump_threshold(bump_k, spec.fraction_digits, spec.rounding, divisor)
                if max(n_bump, seg_lo) <= seg_hi:
                    add(
                        format_count(next_magnitude, spec),
                        CountSet.interval(max(n_bump, seg_lo), seg_hi),
                    )
                normal_hi = min(seg_hi, n_bump - 1)
            if seg_lo > normal_hi:
                continue
            quantum = _quantum(spec.fraction_digits)
            k = _round_value(decimal.Decimal(seg_lo) / divisor, spec)
            k_max = _round_value(decimal.Decimal(normal_hi) / divisor, spec)
            patterns = {
                key: parse_pattern(compact_format[key][str(magnitude)])
                for key in compact_format
                if str(magnitude) in compact_format[key]
            }
            # Fixed-text patterns (e.g. fr "mille") render the affix text for
            # every count routed to them, independent of the scaled value.
            for key, pattern in patterns.items():
                if '0' not in pattern.pattern and '#' not in pattern.pattern:
                    display = _unquote(pattern.prefix[0] + pattern.suffix[0])
                    pieces: list = []
                    _extend_plural_pieces(
                        pieces,
                        analyzer,
                        compact_format,
                        magnitude,
                        key,
                        seg_lo,
                        normal_hi,
                        divisor,
                        d,
                    )
                    add(display, CountSet(pieces))
            digit_patterns = {
                key: pattern
                for key, pattern in patterns.items()
                if '0' in pattern.pattern or '#' in pattern.pattern
            }
            if not digit_patterns:
                continue
            patterns = digit_patterns
            uniform = len({pattern.pattern for pattern in patterns.values()}) == 1
            steps = 0
            while k <= k_max:
                band_lo, band_hi = _band_integers(
                    k, spec.fraction_digits, spec.rounding, divisor,
                )
                band_lo = max(band_lo, seg_lo)
                band_hi = min(band_hi, normal_hi)
                if band_lo <= band_hi:
                    if uniform:
                        pattern = next(iter(patterns.values()))
                        display = pattern.apply(
                            k,
                            locale,
                            decimal_quantization=False,
                            numbering_system=spec.numbering_system,
                        )
                        add(display, CountSet.interval(band_lo, band_hi))
                    else:
                        for i_value in range(band_lo // divisor, band_hi // divisor + 1):
                            sub_lo = max(band_lo, i_value * divisor)
                            sub_hi = min(band_hi, (i_value + 1) * divisor - 1)
                            for category, class_set in analyzer.categories(i_value, d).items():
                                for scaled_is_one, piece_set in _split_zero_remainder(
                                    class_set, i_value, d,
                                ):
                                    effective = _resolve_pattern_key(
                                        compact_format,
                                        magnitude,
                                        category,
                                        scaled_is_one=scaled_is_one,
                                    )
                                    pattern = patterns.get(effective)
                                    if pattern is None:
                                        continue
                                    display = pattern.apply(
                                        k,
                                        locale,
                                        decimal_quantization=False,
                                        numbering_system=spec.numbering_system,
                                    )
                                    shifted = piece_set.shift(i_value * divisor)
                                    add(
                                        display,
                                        shifted.intersect(CountSet.interval(sub_lo, sub_hi)),
                                    )
                k += quantum
                steps += 1
                if steps > _MAX_SCAN:
                    raise ReconcileError('display decomposition too large to enumerate')
    return result


def _decompose_iterated(spec, counts, lo, hi, add) -> None:
    """Displays that differ per count (plain integers); iterate, but bounded."""
    subset = counts.intersect(CountSet.interval(lo, hi))
    value = subset.successor(-1) if not subset.is_empty() else None
    iterated = 0
    while value is not None:
        add(format_count(value, spec), CountSet.point(value))
        iterated += 1
        if iterated > _MAX_SCAN:
            raise ReconcileError('too many distinct displays to enumerate')
        value = subset.successor(value)


def _round_value(value: decimal.Decimal, spec: FormatSpec) -> decimal.Decimal:
    return value.quantize(_quantum(spec.fraction_digits), rounding=spec.rounding)


# ---------------------------------------------------------------------------
# Ledger model and reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerRow:
    """One ledger row: the original display, optional branch and bounds.

    :param key: row identifier (e.g. row number) used by subtotals.
    :param display: the originally recorded compact display string.
    :param branch: optional branch (分库) identifier selecting the per-branch
                   `FormatSpec` of a candidate setting.
    :param bounds: optional inclusive ``(lower, upper)`` integer bounds for
                   the true count.
    """

    key: Hashable
    display: str
    branch: Hashable | None = None
    bounds: tuple[int, int] | None = None


@dataclass(frozen=True)
class Subtotal:
    """A paper subtotal: the rows it covers and the total it must match."""

    rows: tuple[Hashable, ...]
    total: int


class _Setting:
    """A normalized candidate setting: branch -> FormatSpec."""

    def __init__(self, setting: FormatSpec | Mapping[Hashable, FormatSpec]) -> None:
        if isinstance(setting, FormatSpec):
            self.mapping: dict[Hashable, FormatSpec] = {None: setting}
        else:
            self.mapping = dict(setting)
            if not self.mapping:
                raise ReconcileError('a setting must contain at least one FormatSpec')
        for spec in self.mapping.values():
            if not isinstance(spec, FormatSpec):
                raise ReconcileError(f'invalid FormatSpec {spec!r}')

    def spec_for(self, branch: Hashable) -> FormatSpec:
        if branch in self.mapping:
            return self.mapping[branch]
        if None in self.mapping:
            return self.mapping[None]
        raise ReconcileError(f'no display spec for branch {branch!r}')


@dataclass(frozen=True)
class Failure:
    """Why a candidate setting did not reconcile."""

    setting: Mapping[Hashable, FormatSpec]
    reason: str


class _ComponentResult:
    __slots__ = (
        'keys',
        'exact',
        'assignment',
        'free_var',
        'free_domain',
        'pivot_exprs',
        'domains',
    )

    def __init__(self, keys, exact, assignment, free_var, free_domain, pivot_exprs, domains):
        self.keys = keys
        self.exact = exact
        self.assignment = assignment
        self.free_var = free_var
        self.free_domain = free_domain
        self.pivot_exprs = pivot_exprs  # var -> (Fraction const, Fraction coeff on free_var)
        self.domains = domains


def _eliminate(equations: list[tuple[dict, int]]) -> dict | None:
    """Gaussian elimination; returns pivots var -> (const, {free: coeff})."""
    pivots: dict[Hashable, tuple[Fraction, dict]] = {}
    for coeffs, rhs in equations:
        const = Fraction(rhs)
        expr = {var: Fraction(c) for var, c in coeffs.items() if c}
        for var in list(expr):
            if var in pivots:
                coeff = expr.pop(var)
                pconst, pexpr = pivots[var]
                const -= coeff * pconst
                for free_var, free_coeff in pexpr.items():
                    expr[free_var] = expr.get(free_var, Fraction(0)) + coeff * free_coeff
        expr = {var: c for var, c in expr.items() if c}
        if not expr:
            if const != 0:
                return None
            continue
        var = min(expr, key=repr)
        coeff = expr.pop(var)
        pivots[var] = (const / coeff, {fv: -fc / coeff for fv, fc in expr.items()})
    return pivots


def _compose(pivots: dict, free_vars: list) -> dict | None:
    """Compose pivot expressions so each is const + coeff * (single free var)."""
    if len(free_vars) > 1:
        return None
    free_var = free_vars[0] if free_vars else None
    composed = {}
    for var, (const, expr) in pivots.items():
        const = Fraction(const)
        expr = dict(expr)
        # Chain substitutions until only free variables remain.
        while any(v in pivots for v in expr):
            for inner in list(expr):
                if inner in pivots:
                    coeff = expr.pop(inner)
                    inner_const, inner_expr = pivots[inner]
                    const += coeff * inner_const
                    for fv, fc in inner_expr.items():
                        expr[fv] = expr.get(fv, Fraction(0)) + coeff * fc
        expr = {v: c for v, c in expr.items() if c}
        if any(v != free_var for v in expr):
            return None
        composed[var] = (
            const,
            expr.get(free_var, Fraction(0)) if free_var is not None else Fraction(0),
        )
    return composed


def _solve_component(keys, equations, domains) -> _ComponentResult | None:
    pivots = _eliminate(equations)
    if pivots is None:
        return None
    free_vars = [key for key in keys if key not in pivots]
    if len(free_vars) <= 1:
        result = _solve_low_nullity(keys, pivots, free_vars, domains)
        if result is not None:
            return result
    return _search_component(keys, pivots, free_vars, domains)


def _solve_low_nullity(keys, pivots, free_vars, domains) -> _ComponentResult | None:
    free_var = free_vars[0] if free_vars else None
    composed = _compose(pivots, free_vars)
    if composed is None:
        return None
    if free_var is None:
        assignment = {}
        for var, (const, _coeff) in composed.items():
            if const.denominator != 1 or int(const) not in domains[var]:
                return None
            assignment[var] = int(const)
        return _ComponentResult(keys, True, assignment, None, None, composed, domains)
    free_domain = domains[free_var]
    for var, (const, coeff) in composed.items():
        if coeff == 0:
            if const.denominator != 1 or int(const) not in domains[var]:
                return None
            continue
        # x_var = coeff * x_free + const must land in domains[var].
        numerator = coeff.numerator
        denominator = coeff.denominator
        shifted_const = const * denominator  # x_var = (num * x_free + shifted_const) / den
        if shifted_const.denominator != 1:
            return None  # x_var can never be integral
        shifted_const = int(shifted_const)
        scaled = domains[var].affine(denominator, 0)
        free_domain = free_domain.intersect(scaled.preimage_affine(numerator, shifted_const))
    if free_domain.is_empty():
        return None
    witness = free_domain.minimum()
    assignment = {free_var: witness}
    for var, (const, coeff) in composed.items():
        value = coeff * witness + const
        assignment[var] = int(value)
    return _ComponentResult(keys, True, assignment, free_var, free_domain, composed, domains)


def _search_component(
    keys, pivots, free_vars, domains, budget=None,
) -> _ComponentResult | None:
    """Bounded backtracking search for underdetermined components."""
    if budget is None:
        budget = [10_000]
    if not free_vars:
        composed = _compose(pivots, [])
        if composed is None:
            return None
        assignment = {}
        for var, (const, _coeff) in composed.items():
            if const.denominator != 1 or int(const) not in domains[var]:
                return None
            assignment[var] = int(const)
        return _ComponentResult(keys, False, assignment, None, None, composed, domains)
    free_var = free_vars[0]
    domain = domains[free_var]
    value = domain.successor(-1) if not domain.is_empty() else None
    while value is not None:
        budget[0] -= 1
        if budget[0] < 0:
            raise ReconcileError('subtotal system too underdetermined to solve exactly')
        new_pivots = {}
        for var, (const, expr) in pivots.items():
            coeff = expr.get(free_var, Fraction(0))
            new_expr = {fv: fc for fv, fc in expr.items() if fv != free_var}
            new_pivots[var] = (const + coeff * value, new_expr)
        new_domains = dict(domains)
        new_domains[free_var] = CountSet.point(value)
        remaining = free_vars[1:]
        result = None
        if len(remaining) <= 1:
            result = _solve_low_nullity(keys, new_pivots, remaining, new_domains)
        if result is None:
            result = _search_component(keys, new_pivots, remaining, new_domains, budget)
        if result is not None:
            result.exact = False
            result.assignment[free_var] = value
            return result
        value = domain.successor(value)
    return None


class Bucket:
    """One common new-table display bucket for two rows.

    :ivar display: the shared display string in the new table.
    :ivar assignment: a full-ledger count assignment (row key -> count)
                      realizing this bucket.
    :ivar setting: the legacy setting (branch -> `FormatSpec`) the
                   assignment reconciles against.
    :ivar new_spec: the new-table `FormatSpec` both rows display through.
    """

    def __init__(
        self,
        display: str,
        assignment: dict,
        setting: Mapping,
        new_spec: FormatSpec,
        row_keys: tuple,
        solution: Solution,
    ) -> None:
        self.display = display
        self.assignment = assignment
        self.setting = setting
        self.new_spec = new_spec
        self.row_keys = row_keys
        self._solution = solution

    def __repr__(self) -> str:
        return f'<{type(self).__name__} {self.display!r}>'

    def verify(self) -> bool:
        """Replay the assignment with Babel and check every constraint."""
        return self._solution.verify(self.assignment) and all(
            format_count(self.assignment[key], self.new_spec) == self.display
            for key in self.row_keys
        )


class Solution:
    """One reconciled ledger under one candidate legacy setting."""

    def __init__(self, rows, subtotals, setting: _Setting, components, assignment) -> None:
        self._rows = rows
        self._subtotals = subtotals
        self._setting = setting
        self._components = components
        self.assignment = assignment

    @property
    def setting(self) -> Mapping[Hashable, FormatSpec]:
        """The legacy setting as a branch -> `FormatSpec` mapping."""
        return dict(self._setting.mapping)

    def spec_for(self, key: Hashable) -> FormatSpec:
        """The legacy `FormatSpec` applying to a row."""
        return self._setting.spec_for(self._rows[key].branch)

    def verify(self, assignment: Mapping | None = None) -> bool:
        """Replay counts with Babel: displays and subtotals must all match."""
        if assignment is None:
            assignment = self.assignment
        for key, row in self._rows.items():
            if (
                format_count(assignment[key], self._setting.spec_for(row.branch))
                != row.display
            ):
                return False
        for subtotal in self._subtotals:
            if sum(assignment[key] for key in subtotal.rows) != subtotal.total:
                return False
        return True

    def _component_of(self, key: Hashable) -> _ComponentResult:
        for component in self._components:
            if key in component.keys:
                return component
        raise ReconcileError(f'unknown row {key!r}')

    def possible_counts(self, key: Hashable) -> int | CountSet:
        """The exact counts a row can take in some full solution.

        Returns the plain integer when only one count is possible.
        """
        component = self._component_of(key)
        if not component.exact:
            raise ReconcileError(f'row {key!r} belongs to an underdetermined component')
        if component.free_var is None:
            result = CountSet.point(component.assignment[key])
        elif key == component.free_var:
            result = component.free_domain
        else:
            const, coeff = component.pivot_exprs[key]
            if coeff == 0:
                result = CountSet.point(int(const))
            else:
                image = _rational_image(component.free_domain, coeff, const)
                result = image.intersect(component.domains[key])
        if result.is_singleton():
            return result.singleton_value()
        return result

    def common_buckets(
        self,
        key_a: Hashable,
        key_b: Hashable,
        new_spec: FormatSpec,
    ) -> list[Bucket]:
        """New-table displays two rows can share in one complete solution.

        Only buckets realizable under this solution's legacy setting and a
        single full subtotal-consistent assignment are reported; each bucket
        carries a replayable full-ledger assignment.
        """
        if key_a == key_b:
            raise ReconcileError('merge buckets require two distinct rows')
        comp_a = self._component_of(key_a)
        comp_b = self._component_of(key_b)
        if not (comp_a.exact and comp_b.exact):
            raise ReconcileError('merge buckets require exactly solved components')
        if comp_a is comp_b:
            pairs = self._bucket_pairs_same(comp_a, key_a, key_b, new_spec)
        else:
            pairs = self._bucket_pairs_independent(key_a, key_b, new_spec)
        return [
            Bucket(display, assignment, self.setting, new_spec, (key_a, key_b), self)
            for display, assignment in pairs
        ]

    def _full_assignment(self, overrides: dict) -> dict:
        assignment = dict(self.assignment)
        assignment.update(overrides)
        return assignment

    def _bucket_pairs_independent(self, key_a, key_b, new_spec) -> list[tuple[str, dict]]:
        comp_a = self._component_of(key_a)
        comp_b = self._component_of(key_b)
        displays_a = _decompose_displays(new_spec, _as_count_set(self.possible_counts(key_a)))
        displays_b = _decompose_displays(new_spec, _as_count_set(self.possible_counts(key_b)))
        pairs = []
        for display in sorted(set(displays_a) & set(displays_b)):
            overrides = _component_overrides(comp_a, key_a, displays_a[display].minimum())
            overrides.update(_component_overrides(comp_b, key_b, displays_b[display].minimum()))
            pairs.append((display, self._full_assignment(overrides)))
        return pairs

    def _bucket_pairs_same(self, component, key_a, key_b, new_spec) -> list[tuple[str, dict]]:
        counts_a = _as_count_set(self.possible_counts(key_a))
        counts_b = _as_count_set(self.possible_counts(key_b))
        determined_a = _determined_value(component, key_a)
        determined_b = _determined_value(component, key_b)
        if determined_a is not None and determined_b is not None:
            display = format_count(determined_a, new_spec)
            if display == format_count(determined_b, new_spec):
                return [(display, self._full_assignment({}))]
            return []
        if determined_a is not None:
            display = format_count(determined_a, new_spec)
            feasible = counts_b.intersect(format_inverse(new_spec, display))
            if feasible.is_empty():
                return []
            overrides = _component_overrides(component, key_b, feasible.minimum())
            return [(display, self._full_assignment(overrides))]
        if determined_b is not None:
            display = format_count(determined_b, new_spec)
            feasible = counts_a.intersect(format_inverse(new_spec, display))
            if feasible.is_empty():
                return []
            overrides = _component_overrides(component, key_a, feasible.minimum())
            return [(display, self._full_assignment(overrides))]
        # Both rows vary with the component's free variable:
        # x_b = (num * x_a + shifted) / den.
        num, den, shifted = _relation_between(component, key_a, key_b)
        scaled_b = counts_b.affine(den, 0)
        feasible_a = counts_a.intersect(scaled_b.preimage_affine(num, shifted))
        if feasible_a.is_empty():
            return []
        pairs = []
        for display, subset in sorted(_decompose_displays(new_spec, feasible_a).items()):
            inverse = format_inverse(new_spec, display).affine(den, 0)
            joint = subset.intersect(inverse.preimage_affine(num, shifted))
            if joint.is_empty():
                continue
            value_a = joint.minimum()
            overrides = _component_overrides(component, key_a, value_a)
            pairs.append((display, self._full_assignment(overrides)))
        return pairs


def _as_count_set(value: int | CountSet) -> CountSet:
    return CountSet.point(value) if isinstance(value, int) else value


def _component_overrides(component, key: Hashable, value: int) -> dict:
    """Recompute a whole component's assignment with ``key`` fixed to ``value``."""
    if component.free_var is None:
        return {}
    if key == component.free_var:
        free_value = value
    else:
        const, coeff = component.pivot_exprs[key]
        free_fraction = (Fraction(value) - const) / coeff
        if free_fraction.denominator != 1:
            raise ReconcileError(f'value {value} is not attainable for row {key!r}')
        free_value = int(free_fraction)
    overrides = {component.free_var: free_value}
    for var, (const, coeff) in component.pivot_exprs.items():
        overrides[var] = int(const + coeff * free_value)
    return overrides


def _determined_value(component, key: Hashable) -> int | None:
    """The forced value of a row in its component, or None if it varies."""
    if component.free_var is None:
        return component.assignment[key]
    if key == component.free_var:
        return None
    const, coeff = component.pivot_exprs[key]
    if coeff == 0:
        return int(const)
    return None


def _rational_image(domain: CountSet, coeff: Fraction, const: Fraction) -> CountSet:
    """Image ``{(coeff * x + const) : x in domain}`` for rational coeff."""
    numerator, denominator = coeff.numerator, coeff.denominator
    shifted_const = const * denominator
    if shifted_const.denominator != 1:
        raise ReconcileError('non-integral rational image')
    # y = (num * x + sc) / den  <=>  den * y = num * x + sc
    # so the image is {y : den * y in domain.affine(num, sc)}.
    return domain.affine(numerator, int(shifted_const)).preimage_affine(denominator, 0)


def _relation_between(component, key_a, key_b) -> tuple[int, int, int]:
    """Relation ``x_b = (num * x_a + shifted) / den`` between two rows that
    both vary with their component's free variable."""
    free_var = component.free_var
    if key_a == free_var:
        const_b, coeff_b = component.pivot_exprs[key_b]
        alpha, beta = coeff_b, const_b
    else:
        const_a, coeff_a = component.pivot_exprs[key_a]
        if key_b == free_var:
            alpha = Fraction(1, 1) / coeff_a
            beta = -const_a / coeff_a
        else:
            const_b, coeff_b = component.pivot_exprs[key_b]
            alpha = coeff_b / coeff_a
            beta = const_b - alpha * const_a
    numerator, denominator = alpha.numerator, alpha.denominator
    shifted = beta * denominator
    if shifted.denominator != 1:
        raise ReconcileError('non-integral relation between rows')
    return numerator, denominator, int(shifted)


class Reconciliation:
    """Result of `reconcile_ledger`."""

    def __init__(self, solutions: list[Solution], failures: list[Failure]) -> None:
        self.solutions = solutions
        self.failures = failures

    @property
    def is_reconciled(self) -> bool:
        """Whether at least one candidate setting reconciled the ledger."""
        return bool(self.solutions)

    def __bool__(self) -> bool:
        return self.is_reconciled


def reconcile_ledger(
    rows: Iterable[LedgerRow],
    settings: Iterable[FormatSpec | Mapping[Hashable, FormatSpec]],
    subtotals: Iterable[Subtotal],
    *,
    upper_bound: int = DEFAULT_UPPER_BOUND,
) -> Reconciliation:
    """Reconcile one ledger (盘点册) against candidate legacy settings.

    Every candidate setting is tried independently; a setting reconciles
    only if one single row-level count assignment reproduces every original
    display under that setting and matches every paper subtotal at once.

    >>> rows = [LedgerRow('A', '2K'), LedgerRow('C', '1K', bounds=(1000, 1000))]
    >>> spec = FormatSpec(locale='en_US', rounding='ROUND_HALF_EVEN')
    >>> result = reconcile_ledger(rows, [spec], [Subtotal(('A', 'C'), 3500)])
    >>> result.is_reconciled
    True
    >>> solution = result.solutions[0]
    >>> solution.assignment == {'A': 2500, 'C': 1000}
    True
    >>> solution.possible_counts('C')
    1000
    """
    row_map: dict[Hashable, LedgerRow] = {}
    for row in rows:
        if row.key in row_map:
            raise ReconcileError(f'duplicate row key {row.key!r}')
        if row.bounds is not None:
            lo, hi = row.bounds
            if lo < 0 or lo > hi:
                raise ReconcileError(f'invalid bounds {row.bounds!r} for row {row.key!r}')
        row_map[row.key] = row
    subtotals = list(subtotals)
    for subtotal in subtotals:
        for key in subtotal.rows:
            if key not in row_map:
                raise ReconcileError(f'subtotal references unknown row {key!r}')
    solutions: list[Solution] = []
    failures: list[Failure] = []
    for raw_setting in settings:
        setting = _Setting(raw_setting)
        try:
            solution = _reconcile_with_setting(row_map, setting, subtotals, upper_bound)
        except ReconcileError as exc:
            failures.append(Failure(setting.mapping, str(exc)))
            continue
        if solution is None:
            failures.append(
                Failure(setting.mapping, 'subtotals cannot be matched simultaneously'),
            )
            continue
        solutions.append(solution)
    return Reconciliation(solutions, failures)


def _reconcile_with_setting(
    row_map, setting: _Setting, subtotals, upper_bound,
) -> Solution | None:
    domains: dict[Hashable, CountSet] = {}
    for key, row in row_map.items():
        spec = setting.spec_for(row.branch)
        lo, hi = row.bounds if row.bounds is not None else (0, upper_bound)
        domain = format_inverse(spec, row.display, lo, hi)
        if domain.is_empty():
            raise ReconcileError(
                f'row {key!r} has no count consistent with display {row.display!r}',
            )
        domains[key] = domain
    # Connected components of rows via subtotals.
    parent = {key: key for key in row_map}

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for subtotal in subtotals:
        keys = list(subtotal.rows)
        for other in keys[1:]:
            parent[find(keys[0])] = find(other)
    components: dict[Hashable, dict] = {}
    for key in row_map:
        components.setdefault(find(key), {'keys': [], 'equations': []})['keys'].append(key)
    for subtotal in subtotals:
        if not subtotal.rows:
            if subtotal.total != 0:
                return None
            continue
        root = find(subtotal.rows[0])
        coeffs = {}
        for key in subtotal.rows:
            coeffs[key] = coeffs.get(key, 0) + 1
        components[root]['equations'].append((coeffs, subtotal.total))
    results = []
    assignment: dict[Hashable, int] = {}
    for component in components.values():
        result = _solve_component(component['keys'], component['equations'], domains)
        if result is None:
            return None
        results.append(result)
        assignment.update(result.assignment)
    solution = Solution(row_map, subtotals, setting, results, assignment)
    if not solution.verify():
        raise ReconcileError('internal inconsistency: assignment does not replay')
    return solution
