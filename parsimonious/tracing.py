"""Opt-in parse evidence ("receipts") for packrat parses.

A :class:`ParseTrace` is collected only when a parse is explicitly started with
``trace=True``.  It records every *real* grammar check that executes while
matching--named or anonymous, succeeding or failing, positive or negated--along
with the position it ran at, the range it actually consumed, and the records of
the checks it depended on.

Two views are offered:

* The full :attr:`ParseTrace.records` log, which keeps every executed check,
  including ordinary failures and checks that ran inside alternatives which
  were later abandoned.  Packrat cache hits do not execute anything again; they
  reuse the original record and bump its reuse counter.

* The :meth:`ParseTrace.accepted_occurrences` view, which follows the actual
  final parse tree and therefore contains only evidence belonging to the
  derivation that was adopted.  Checks from abandoned alternation branches stay
  in the full log but never leak into this view.

The trace machinery is allocated per parse, so two independent incoming
documents never share evidence, and ordinary (non-traced) parses pay no cost at
all.

"""
from collections import defaultdict

from parsimonious.exceptions import ParseError


class _TraceMarker:
    """A sentinel stored on a record while a traced parse is in flight."""

    __slots__ = ()

    def __repr__(self):
        return '<%s>' % self.__class__.__name__


class _InProgress(_TraceMarker):
    """Marks a check whose evaluation is still on the call stack."""


class _NoMatch(_TraceMarker):
    """Marks a check that genuinely failed."""


TRACE_IN_PROGRESS = _InProgress()
TRACE_NO_MATCH = _NoMatch()


class _TracedCache(defaultdict):
    """A packrat cache that can point back at its owning :class:`ParseTrace`.

    The stock ``defaultdict`` is implemented in C and refuses arbitrary
    attributes, so we give it a subclass with a slot for the trace object.
    This preserves the existing ``cache[id(expr)][pos]`` convention.

    """

    __slots__ = ['trace']

    def __init__(self):
        super().__init__(dict)
        self.trace = None


class TraceRecord:
    """Evidence of one real evaluation of an expression at one position.

    Consider these immutable once the parse has finished.  A repeated check at
    one position evaluates only once (thanks to the packrat cache): further
    consults reuse this record and increment :attr:`reused`, while its full
    multiplicity within the adopted derivation is recoverable from the parse
    tree via :meth:`ParseTrace.accepted_occurrences`.

    """

    __slots__ = ['expr', 'start', 'result', '_children',
                 'negation_depth', 'reused']

    def __init__(self, expr, pos, negation_depth):
        self.expr = expr
        self.start = pos
        # A Node, TRACE_NO_MATCH, or TRACE_IN_PROGRESS while evaluating.
        self.result = TRACE_IN_PROGRESS
        # Union of dependency evidence: ``None`` for a leaf, a single
        # TraceRecord when there is exactly one child, or a list once there are
        # several.  Most expressions have one dependency, so avoiding a list
        # for them saves a large amount of memory on big inputs.  Adjacent
        # repeats of the same cached record are collapsed (their count is in
        # ``reused``); full multiplicity is recoverable from the parse tree.
        self._children = None
        # Number of enclosing negative lookaheads at the time this check ran.
        self.negation_depth = negation_depth
        # How many later packrat cache hits reused this exact evaluation.
        self.reused = 0

    @property
    def name(self):
        """The rule name of the expression, or ``''`` for anonymous ones."""
        return self.expr.name

    @property
    def end(self):
        """The position just past what the check actually consumed.

        Failed and in-progress checks, plus zero-width lookaheads, end where
        they started; successful checks inherit the end of their node.

        """
        result = self.result
        if result is TRACE_NO_MATCH or result is TRACE_IN_PROGRESS:
            return self.start
        return result.end

    @property
    def success(self):
        """Whether the check matched."""
        return self.result is not TRACE_NO_MATCH

    @property
    def negative(self):
        """Whether the check ran under an odd number of negations."""
        return bool(self.negation_depth % 2)

    @property
    def consumed(self):
        """The ``(start, end)`` range actually consumed by the check.

        Lookaheads and failed checks consume nothing, so both ends are equal.

        """
        return self.start, self.end

    @property
    def node(self):
        """The resulting parse node, or ``None`` if the check failed."""
        return None if self.result is TRACE_NO_MATCH else self.result

    @property
    def children(self):
        """The distinct dependency records, as a tuple (empty for a leaf)."""
        children = self._children
        if children is None:
            return ()
        if isinstance(children, list):
            return tuple(children)
        return (children,)

    def _add_child(self, record):
        children = self._children
        if children is None:
            self._children = record
        elif isinstance(children, list):
            if children[-1] is not record:
                # Packrat reuses inside a quantifier consult the same record
                # over and over; collapse those adjacent repeats.
                children.append(record)
        elif children is not record:
            self._children = [children, record]

    def __repr__(self):
        label = self.expr.name or self.expr.__class__.__name__
        verdict = 'ok' if self.success else 'fail'
        neg = ' negative' if self.negative else ''
        reuse = ' reused=%d' % self.reused if self.reused else ''
        return '<TraceRecord %s @%d..%d %s%s%s>' % (
            label, self.start, self.end, verdict, neg, reuse)


class ParseTrace:
    """The evidence collected by a single traced parse.

    Instances are created for you when parsing with ``trace=True``; they are not
    meant to be constructed directly in normal use.  While tracing, the packrat
    cache stores :class:`TraceRecord` objects instead of bare nodes, so no
    parallel index is kept.

    """

    def __init__(self, text):
        self.text = text
        #: Packrat cache for the parse.  A ``trace`` attribute points back here
        #: so the existing ``(text, pos, cache, error)`` call convention is
        #: preserved.
        self.cache = _TracedCache()
        self.cache.trace = self
        self.error = ParseError(text)
        self._records = []
        self._stack = []
        self._negation_depth = 0
        #: Number of real (cache-missing) grammar evaluations executed.
        self.match_calls = 0
        #: Number of packrat cache hits that reused an earlier evaluation.
        self.cache_hits = 0

    # -- Hooks called from Expression.match_core ---------------------------

    def begin(self, expr, pos):
        """Open a record for a cache-missing evaluation of ``expr`` at ``pos``."""
        record = TraceRecord(expr, pos, self._negation_depth)
        self._records.append(record)
        self.cache[id(expr)][pos] = record
        if self._stack:
            self._stack[-1]._add_child(record)
        self._stack.append(record)
        self.match_calls += 1
        return record

    def finish(self, record, node):
        """Finalize ``record`` with the node it produced (``None`` = failure)."""
        record.result = TRACE_NO_MATCH if node is None else node
        if self._stack and self._stack[-1] is record:
            self._stack.pop()

    def abandon(self, record):
        """Roll back the open stack if an evaluation raised."""
        if self._stack and self._stack[-1] is record:
            self._stack.pop()

    def reuse(self, record):
        """Account for a packrat cache hit on an existing record."""
        record.reused += 1
        self.cache_hits += 1
        if self._stack:
            self._stack[-1]._add_child(record)

    def push_negation(self):
        """Enter a negative lookahead; flips the negation context inside it."""
        self._negation_depth += 1

    def pop_negation(self):
        self._negation_depth -= 1

    # -- Public read-only views --------------------------------------------

    @property
    def records(self):
        """All unique records, in the order their checks first executed."""
        return self._records

    @property
    def named_records(self):
        """Records belonging to named rules, in execution order."""
        return [record for record in self._records if record.expr.name]

    @property
    def root(self):
        """The record of the top-level expression."""
        return self._records[0] if self._records else None

    def at(self, pos):
        """Return all records whose check started at ``pos``."""
        return [record for record in self._records if record.start == pos]

    def find(self, name, pos=None):
        """Return the first record for rule ``name`` (optionally at ``pos``)."""
        for record in self._records:
            if record.expr.name == name and (pos is None or record.start == pos):
                return record
        return None

    def findall(self, name, pos=None):
        """Return every record for rule ``name`` (optionally at ``pos``)."""
        return [record for record in self._records
                if record.expr.name == name and
                (pos is None or record.start == pos)]

    def accepted_occurrences(self, root_node=None):
        """Records of the adopted derivation, in tree order, with multiplicity.

        The final parse tree defines exactly which checks the winning
        derivation used: abandoned alternation branches are absent, while a
        shared check consulted twice at one position shows up twice.  The
        interior checks of lookaheads (which have no parse-tree children) are
        expanded from their lookahead record, including the failed inner check
        that makes a successful negative lookahead hold.

        """
        if root_node is None:
            root_node = self.root.node if self.root is not None else None
        if root_node is None:
            return []

        from parsimonious.expressions import Lookahead

        occurrences = []
        expanded = set()

        def expand_interior(record):
            for child in record.children:
                occurrences.append(child)
                if id(child) not in expanded:
                    expanded.add(id(child))
                    expand_interior(child)

        def walk_node(node):
            record = self.cache.get(id(node.expr), {}).get(node.start)
            if record is None:
                return
            occurrences.append(record)
            if isinstance(node.expr, Lookahead):
                # The inner check leaves no node in the tree; recover it from
                # the record's own dependency list.
                if id(record) not in expanded:
                    expanded.add(id(record))
                    expand_interior(record)
            for child in node.children:
                walk_node(child)

        walk_node(root_node)
        return occurrences

    @property
    def accepted_records(self):
        """Unique records of the adopted derivation, in first-seen order."""
        seen = set()
        unique = []
        for record in self.accepted_occurrences():
            if id(record) not in seen:
                seen.add(id(record))
                unique.append(record)
        return unique

    @property
    def abandoned_records(self):
        """Records that executed but belong to no adopted derivation."""
        accepted = {id(record) for record in self.accepted_records}
        return [record for record in self._records
                if id(record) not in accepted]

    def __len__(self):
        return len(self._records)

    def __iter__(self):
        return iter(self._records)

    def __repr__(self):
        return '<ParseTrace records=%d match_calls=%d cache_hits=%d>' % (
            len(self._records), self.match_calls, self.cache_hits)
