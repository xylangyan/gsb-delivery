"""Append-only scan archives with preserved search windows.

This module adds the "shared read" companion to :mod:`parse`:

* An :class:`AppendOnlyArchive` holds one append-only original input (the
  scan archive).  Appending (``append`` / ``stamp``) only adds characters at
  the end; the prefix never changes.
* :meth:`AppendOnlyArchive.window` opens a :class:`SearchWindow` pinned to a
  right endpoint (``end``).  A window keeps delivering matches in the order
  produced by the ordinary compiled regex on that actual window -- the same
  order as ``re.finditer(pattern, text[:end])`` -- even after the archive has
  grown and other windows have advanced.
* Iterating a window is the *initial screening* pass: it only reports field
  ranges (:class:`ScreenedMatch`) and never runs a converter.  Calling
  :meth:`ScreenedMatch.evaluate_result` / :meth:`ScreenedMatch.review` is the
  *review* pass, which really converts the captured values.
* Conversion outcomes -- including failures -- are memoised per archive and
  keyed by the field rule, the physical capture location and the captured
  text.  The same physical match reached through different windows reuses the
  first result (or the first failure); different field rules or different
  physical positions never share an entry.
* The bounded entry (``radius`` / ``bounded``, e.g. ``radius=64``) accepts the
  user's declaration that a field pattern reads at most ``radius`` original
  characters on either side of a match position.  Short-tail windows then
  reuse the sealed long prefix instead of re-running the full search.

The legacy :func:`parse.parse`, :func:`parse.search` and
:func:`parse.findall` entry points keep their original signatures and
non-empty-match behaviour.
"""

from __future__ import annotations

from . import Parser
from . import Result

__all__ = [
    "AppendOnlyArchive",
    "Archive",
    "ScanArchive",
    "SharedArchive",
    "SharedRead",
    "SharedReader",
    "CoReader",
    "ArchiveReader",
    "ScanReader",
    "SearchWindow",
    "Window",
    "ReadWindow",
    "WindowReader",
    "ScreenedMatch",
    "Screened",
    "FieldMatch",
    "ScanMatch",
    "Registration",
    "RegistrationPoint",
    "FieldRange",
    "ConversionMemo",
    "ConversionCache",
    "ResultCache",
    "ConversionOutcome",
    "Stamp",
    "shared_read",
    "open_archive",
    "scan_archive",
    "open_shared_read",
    "read_shared",
    "read_archive",
]


def _normalise_radius(radius, bounded, context):
    """Normalise the optional bounded-read declaration.

    The declaration is only meaningful for the bounded shared-read entry and
    must be a non-negative integer (the documented value is 64).
    """
    value = radius
    if value is None:
        value = bounded
    if value is None:
        value = context
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            "bounded read radius must be a non-negative integer of "
            "original characters (for example 64), got %r" % (value,)
        )
    return value


class Stamp(object):
    """A single append/stamp boundary in an :class:`AppendOnlyArchive`."""

    __slots__ = ("index", "start", "end", "chunk")

    def __init__(self, index, start, end, chunk):
        self.index = index
        self.start = start
        self.end = end
        self.chunk = chunk

    def __repr__(self):
        return "<Stamp #%d [%d, %d) %r>" % (
            self.index,
            self.start,
            self.end,
            self.chunk,
        )


class ConversionOutcome(object):
    """The cached result of converting one field capture.

    A successful conversion stores :attr:`value`; a rejecting converter
    stores the raised exception in :attr:`error` and ``ok`` is false.
    """

    __slots__ = ("ok", "value", "error")

    def __init__(self, ok, value=None, error=None):
        self.ok = ok
        self.value = value
        self.error = error

    def raise_if_failed(self):
        if not self.ok:
            raise self.error
        return self.value

    def __repr__(self):
        if self.ok:
            return "<ConversionOutcome ok=%r>" % (self.value,)
        return "<ConversionOutcome error=%r>" % (self.error,)


class ConversionMemo(object):
    """Memoises converter calls for one archive's physical field captures.

    The cache key identifies the field rule (the underlying converter
    callable plus the parse group), the physical capture span and the exact
    captured text.  Both successful values and raised failures are reused.
    """

    def __init__(self):
        self._entries = {}
        self.invocations = 0
        self.hits = 0

    @staticmethod
    def rule_identity(parser, group):
        converter = parser._type_conversions.get(group)
        # parse wraps extra-type converters in convert_first; unwrap it so the
        # same user field rule shared by several Parser instances keys alike.
        target = getattr(converter, "converter", converter)
        return (id(target), getattr(target, "__name__", None), group)

    def make_key(self, parser, group, span, text):
        start, end = span
        return (self.rule_identity(parser, group), start, end, text)

    def get(self, key):
        entry = self._entries.get(key)
        if entry is None:
            return None
        self.hits += 1
        return entry

    def store(self, key, outcome):
        self._entries[key] = outcome
        return outcome

    def convert(self, parser, match, group, span, text):
        """Return the converted value for one capture, memoising outcome.

        On the first call the parser's own conversion wrapper is invoked with
        the captured text and the physical regex match (mirroring
        ``Parser.evaluate_result``).  Later calls for the same key replay the
        cached value or re-raise the cached failure without invoking the
        converter again.
        """
        key = self.make_key(parser, group, span, text)
        cached = self.get(key)
        if cached is not None:
            return cached.raise_if_failed()

        converter = parser._type_conversions[group]
        self.invocations += 1
        try:
            value = converter(text, match)
        except BaseException as exc:  # noqa: BLE001 - failures are cached too
            self.store(key, ConversionOutcome(False, error=exc))
            raise
        outcome = self.store(key, ConversionOutcome(True, value=value))
        return outcome.value

    def outcome(self, parser, match, group, span, text):
        """Like :meth:`convert` but always returns a :class:`ConversionOutcome`."""
        key = self.make_key(parser, group, span, text)
        cached = self.get(key)
        if cached is not None:
            return cached
        converter = parser._type_conversions[group]
        self.invocations += 1
        try:
            value = converter(text, match)
        except BaseException as exc:  # noqa: BLE001
            return self.store(key, ConversionOutcome(False, error=exc))
        return self.store(key, ConversionOutcome(True, value=value))

    def __len__(self):
        return len(self._entries)


class _ScreeningLedger(object):
    """The latest sealed screening sequence for one parser rule."""

    __slots__ = ("end", "records")

    def __init__(self, end, records):
        self.end = end
        self.records = records


class ScreenedMatch(object):
    """One match produced by the initial screening pass.

    This is a range-only view: constructing it never calls a field converter.
    It proxies the underlying regex ``Match`` span/group methods so callers
    can use the familiar ``m.span()`` / ``m.start()`` / ``m.group()`` API.
    Use :meth:`evaluate_result` (or :meth:`review`) to run the real field
    conversions through the owning archive's memo.
    """

    __slots__ = ("archive", "parser", "match")

    def __init__(self, archive, parser, match):
        self.archive = archive
        self.parser = parser
        self.match = match

    # -- re.Match-compatible range/capture access -------------------------
    def span(self, group=0):
        return self.match.span(group)

    def start(self, group=0):
        return self.match.start(group)

    def end(self, group=0):
        return self.match.end(group)

    def group(self, *groups):
        return self.match.group(*groups)

    def groups(self, default=None):
        return self.match.groups(default)

    def groupdict(self, default=None):
        return self.match.groupdict(default)

    @property
    def span_tuple(self):
        return self.match.span()

    @property
    def start_pos(self):
        return self.match.start()

    @property
    def end_pos(self):
        return self.match.end()

    @property
    def match_start(self):
        return self.match.start()

    @property
    def match_end(self):
        return self.match.end()

    # -- review (real conversion, memoised) ------------------------------
    def evaluate_result(self):
        """Run the field conversions and return a parse :class:`Result`.

        Conversion outcomes for this physical match's field captures are
        reused from the owning archive's :class:`ConversionMemo`, including
        cached failures which are re-raised.
        """
        return self.archive._evaluate_screened(self)

    review = evaluate_result

    def review_outcome(self):
        """Review without raising; return the first failed outcome or Result."""
        return self.archive._review_screened_outcome(self)

    def __repr__(self):
        return "<ScreenedMatch %r>" % (self.match.span(),)

    def __eq__(self, other):
        if isinstance(other, ScreenedMatch):
            return self.match.span() == other.match.span() and (
                self.parser is other.parser
            )
        if isinstance(other, tuple):
            return self.match.span() == other
        return NotImplemented

    def __hash__(self):
        return hash(self.match.span())


class SearchWindow(object):
    """A preserved search window over an :class:`AppendOnlyArchive`.

    The window is pinned to ``end`` (its original right endpoint).  Its
    cursor is independent of every other window: appending to the archive or
    advancing another window never changes this window's endpoint, plan or
    position.  Iterating yields :class:`ScreenedMatch` objects in the order
    of the ordinary regex on the actual bounded window.
    """

    def __init__(self, archive, parser, end, radius=None):
        text_length = len(archive)
        if not isinstance(end, int) or isinstance(end, bool) or end < 0:
            raise ValueError("window end must be a non-negative integer")
        if end > text_length:
            raise ValueError(
                "window end %d is beyond archive length %d" % (end, text_length)
            )
        self.archive = archive
        self.parser = parser
        self.end = end
        self.radius = _normalise_radius(radius, None, None)
        self._plan = None
        self._index = 0

    @property
    def pos(self):
        """Number of screened matches already delivered from this window."""
        return self._index

    @property
    def remaining(self):
        self._ensure_plan()
        return len(self._plan) - self._index

    def _ensure_plan(self):
        if self._plan is None:
            self._plan = self.archive._screen(self.parser, self.end, self.radius)
        return self._plan

    def __iter__(self):
        return self

    def __next__(self):
        plan = self._ensure_plan()
        if self._index >= len(plan):
            raise StopIteration()
        screened = plan[self._index]
        self._index += 1
        return screened

    next = __next__

    def screen(self):
        """Drain and return all not-yet-delivered screened matches."""
        plan = self._ensure_plan()
        rest = plan[self._index:]
        self._index = len(plan)
        return list(rest)

    def all(self):
        """Return every screened match in this window (drains the cursor)."""
        return list(self)

    def spans(self, group=0):
        """Return the spans of the window's matches (drains the cursor)."""
        return [m.span(group) for m in self]

    def review_all(self):
        """Screen the whole window and review every match (memoised)."""
        return [screened.evaluate_result() for screened in self]

    def __repr__(self):
        return "<SearchWindow end=%d pos=%d>" % (self.end, self._index)


# Common aliases for the window type.
Window = SearchWindow
ReadWindow = SearchWindow
WindowReader = SearchWindow


class AppendOnlyArchive(object):
    """An append-only original input shared by several preserved windows.

    Parameters
    ----------
    text:
        Initial archive contents (a ``str``).
    parser:
        A configured :class:`parse.Parser` whose search expression reads the
        registration-point fields.  Alternatively pass ``format`` and the
        conversion ``extra_types`` / ``case_sensitive`` options.
    radius / bounded / context:
        Optional bounded-read declaration: the field pattern is declared to
        read at most this many original characters before and after any match
        position.  Enables prefix reuse for short-tail windows.  This is
        accepted only on this shared-read entry.
    """

    def __init__(
        self,
        text="",
        parser=None,
        *,
        format=None,
        extra_types=None,
        case_sensitive=False,
        radius=None,
        bounded=None,
        context=None,
    ):
        # Allow AppendOnlyArchive(parser) or AppendOnlyArchive(text, parser).
        if isinstance(text, Parser):
            if parser is not None:
                raise TypeError("parser supplied both positionally and as text")
            parser = text
            text = ""
        if parser is None:
            parser = Parser(
                format if format is not None else "",
                extra_types=extra_types,
                case_sensitive=case_sensitive,
            )
        elif format is not None or extra_types is not None:
            raise TypeError(
                "pass either a Parser instance or format/extra_types, not both"
            )

        self._text = text if isinstance(text, str) else str(text)
        self.parser = parser
        self.memo = ConversionMemo()
        self.stamps = []
        self.radius = _normalise_radius(radius, bounded, context)
        self._ledgers = {}
        self.stats = {
            "screens": 0,
            "full_scans": 0,
            "band_scans": 0,
            "reused_records": 0,
        }

    @property
    def text(self):
        return self._text

    @property
    def length(self):
        return len(self._text)

    @property
    def frontier(self):
        """Current append frontier (length of the archive)."""
        return len(self._text)

    def __len__(self):
        return len(self._text)

    def append(self, chunk):
        """Append ``chunk`` to the archive and record a stamp boundary."""
        if not isinstance(chunk, str):
            raise TypeError("archive chunks must be str, got %r" % type(chunk))
        start = len(self._text)
        self._text += chunk
        stamp = Stamp(len(self.stamps), start, len(self._text), chunk)
        self.stamps.append(stamp)
        return stamp

    def stamp(self, chunk=""):
        """Append ``chunk`` (default empty) and stamp the new boundary.

        A stamp is the archive's commit point; windows opened afterwards may
        use the larger frontier as their right endpoint.
        """
        return self.append(chunk)

    def write(self, chunk):
        """File-like alias for :meth:`append`."""
        return self.append(chunk)

    def window(self, end=None, *, radius=None, bounded=None):
        """Open a :class:`SearchWindow` pinned to ``end``.

        ``end`` defaults to the current archive length.  A per-window
        ``radius``/``bounded`` declaration overrides the archive default.
        """
        if end is None:
            end = len(self._text)
        effective_radius = self.radius
        if radius is not None or bounded is not None:
            effective_radius = _normalise_radius(radius, bounded, None)
        return SearchWindow(self, self.parser, end, radius=effective_radius)

    open_window = window
    read_window = window
    search_window = window
    shared_window = window
    co_read = window

    # -- screening -------------------------------------------------------
    def _screen(self, parser, end, radius):
        """Return the ordered :class:`ScreenedMatch` plan for a window.

        Without a radius declaration (or without a sealed ledger) the whole
        bounded window is scanned with the engine's own ``finditer``, giving
        exactly the ordinary-regex order.  With a radius and a previous
        sealed scan at endpoint ``E0``, records ending at least ``radius``
        before ``E0`` are reused; the engine continues from the last reused
        non-empty match's end over the short boundary band.  The assembled
        sequence is the same sequence a full ``finditer`` over the new window
        would produce (this decomposition is fuzz-checked against it).
        """
        self.stats["screens"] += 1
        regex = parser._search_re
        text = self._text
        ledger_key = id(parser)
        ledger = self._ledgers.get(ledger_key)

        if radius is None or ledger is None or end < ledger.end:
            matches = list(regex.finditer(text, 0, end))
            records = [ScreenedMatch(self, parser, m) for m in matches]
            self.stats["full_scans"] += 1
            if radius is not None:
                self._ledgers[ledger_key] = _ScreeningLedger(end, records)
            return records

        if end == ledger.end:
            return list(ledger.records)

        previous_end = ledger.end
        cutoff = max(0, previous_end - radius)
        # Reuse only records that are (a) fully inside the stable radius
        # margin and (b) strictly before the previous scan endpoint: a match
        # ending exactly at the old endpoint may have been truncated by the
        # window bound and can grow into appended characters (for example a
        # greedy run), so it must be recomputed in the boundary band.
        prefix = [
            record
            for record in ledger.records
            if record.match_end < previous_end
            and record.match_end <= cutoff
        ]
        # Never splice between a zero-width match and the longer match that
        # follows it at the same start: end the reused prefix on a non-empty
        # record so the engine continuation cursor is unambiguous.
        while prefix and prefix[-1].match_start == prefix[-1].match_end:
            prefix.pop()

        cursor = prefix[-1].match_end if prefix else 0
        tail_matches = list(regex.finditer(text, cursor, end))
        tail = [ScreenedMatch(self, parser, m) for m in tail_matches]

        records = prefix + tail
        self.stats["band_scans"] += 1
        self.stats["reused_records"] += len(prefix)
        self._ledgers[ledger_key] = _ScreeningLedger(end, records)
        return records

    # -- review with memoisation -----------------------------------------
    def _evaluate_screened(self, screened):
        parser = screened.parser
        m = screened.match
        memo = self.memo

        fixed = list(m.groups())
        for index in parser._fixed_fields:
            if index in parser._type_conversions:
                span = m.span(index + 1)
                fixed[index] = memo.convert(
                    parser, m, index, span, fixed[index]
                )
        fixed_tuple = tuple(fixed[index] for index in parser._fixed_fields)

        named_fields = {}
        spans = {}
        if parser._named_fields:
            groupdict = m.groupdict()
            for group in parser._named_fields:
                original = parser._group_to_name_map[group]
                raw = groupdict[group]
                if group in parser._type_conversions:
                    value = memo.convert(
                        parser, m, group, m.span(group), raw
                    )
                else:
                    value = raw
                named_fields[original] = value
                spans[original] = m.span(group)

        for i, index in enumerate(parser._fixed_fields):
            spans[i] = m.span(index + 1)

        return Result(
            fixed_tuple,
            parser._expand_named_fields(named_fields),
            spans,
        )

    def _review_screened_outcome(self, screened):
        """Review and capture converter failures as outcomes."""
        try:
            return ConversionOutcome(True, value=self._evaluate_screened(screened))
        except BaseException as exc:  # noqa: BLE001
            return ConversionOutcome(False, error=exc)

    def review(self, screened):
        """Memoised review of a :class:`ScreenedMatch` (raises cached errors)."""
        return self._evaluate_screened(screened)

    def review_outcome(self, screened):
        return self._review_screened_outcome(screened)


# Aliases for the archive type.
Archive = AppendOnlyArchive
ScanArchive = AppendOnlyArchive
SharedArchive = AppendOnlyArchive
SharedRead = AppendOnlyArchive
SharedReader = AppendOnlyArchive
CoReader = AppendOnlyArchive
ArchiveReader = AppendOnlyArchive
ScanReader = AppendOnlyArchive

# Aliases for screened matches and the memo.
FieldMatch = ScreenedMatch
ScanMatch = ScreenedMatch
Screened = ScreenedMatch
Registration = ScreenedMatch
RegistrationPoint = ScreenedMatch
FieldRange = ScreenedMatch
ConversionCache = ConversionMemo
ResultCache = ConversionMemo


def shared_read(
    format,
    text="",
    extra_types=None,
    case_sensitive=False,
    *,
    radius=None,
    bounded=None,
    context=None,
):
    """Create an :class:`AppendOnlyArchive` bound to a parse format.

    This is the functional bounded shared-read entry.  The returned archive
    owns the conversion memo and can open preserved windows with
    :meth:`AppendOnlyArchive.window`.
    """
    parser = Parser(
        format,
        extra_types=extra_types,
        case_sensitive=case_sensitive,
    )
    return AppendOnlyArchive(
        text,
        parser,
        radius=radius,
        bounded=bounded,
        context=context,
    )


open_archive = shared_read
scan_archive = shared_read
open_shared_read = shared_read
read_shared = shared_read
read_archive = shared_read
