# -*- coding: utf-8 -*-
"""
Cost-aware replacement approvals for DAWG matching.

The historical ``compile_replaces`` mapping changes one Unicode character to
one other character.  Repair-cabinet work orders need more:

* a replacement applies to an original UTF-8 half-open byte range;
* several candidate spellings may be approved for one range, each with its
  own cost (short aliases);
* one candidate may write several characters for several adjacent originals;
* some original characters must be retained (edited rules may not cover them);
* completed paths consume the original left-to-right and edited byte ranges
  never overlap or repeat; retained originals are free;
* rules copied from the same old physical glyph share one decision and their
  charge is recorded once;
* results are complete BytesDAWG keys, and every real payload stored under
  that key stays attached - equal words never swallow distinct ids.
"""
from __future__ import absolute_import, unicode_literals

import heapq
from collections import defaultdict

DEFAULT_MAX_WITNESSES = 2


class ApprovalError(ValueError):
    """An approval mapping or glyph decision is malformed."""


class ReplaceRule(object):
    """
    One approved replacement candidate.

    ``start``/``end`` are byte offsets in the original UTF-8 word,
    ``spelling`` is the text written there, ``cost`` is charged when the rule
    is used, and ``glyph`` names an old physical glyph shared with other rules.
    Pattern rules are located by their original text instead of by a fixed
    range.
    """

    __slots__ = ('start', 'end', 'spelling', 'cost', 'glyph', 'pattern',
                 'pattern_bytes', 'spelling_bytes')

    def __init__(self, start, end, spelling, cost=1, glyph=None, pattern=False,
                 pattern_bytes=None):
        if not isinstance(spelling, str):
            raise ApprovalError(
                "A replacement spelling must be a unicode string.")
        if not spelling:
            raise ApprovalError("A replacement spelling must not be empty.")
        if cost < 0:
            raise ApprovalError("A replacement cost must be non-negative.")
        if start < 0 or end < start:
            raise ApprovalError("Replacement byte ranges must be ordered.")
        self.start = int(start)
        self.end = int(end)
        self.spelling = spelling
        self.cost = cost
        self.glyph = glyph
        self.pattern = pattern
        self.pattern_bytes = pattern_bytes if pattern else None
        self.spelling_bytes = spelling.encode('utf8')

    def covers(self, start, end):
        return self.start < end and self.end > start

    def located(self, start):
        return ReplaceRule(start, start + len(self.pattern_bytes),
                           self.spelling, self.cost, self.glyph,
                           pattern=True, pattern_bytes=self.pattern_bytes)

    def __repr__(self):
        return "ReplaceRule(%d, %d, %r, cost=%r, glyph=%r)" % (
            self.start, self.end, self.spelling, self.cost, self.glyph)


def _candidates(value):
    """Normalize one approval value to (spelling, cost, glyph) triples."""
    if isinstance(value, str):
        return [(value, 1, None)]
    if isinstance(value, bytes):
        return [(value.decode('utf8'), 1, None)]
    if isinstance(value, tuple):
        if len(value) == 2 and isinstance(value[0], str) \
                and isinstance(value[1], int):
            return [(value[0], value[1], None)]
        if len(value) == 3 and isinstance(value[0], str) \
                and isinstance(value[1], int):
            return [(value[0], value[1], value[2])]
        items = value
    elif isinstance(value, dict):
        result = []
        for spelling, cost in value.items():
            glyph = None
            if isinstance(cost, tuple):
                cost, glyph = cost
            result.append((spelling, cost, glyph))
        return result
    elif isinstance(value, list):
        items = value
    else:
        raise ApprovalError("Unsupported replacement value: %r" % (value,))

    result = []
    for item in items:
        result.extend(_candidates(item))
    return result


def _occurrences(text, needle):
    start = text.find(needle)
    while start != -1:
        yield start
        start = text.find(needle, start + 1)


class CompiledReplaces(object):
    """
    Compiled approval set.

    Plain one-character mappings keep the historical mapping behaviour
    (``compiled[b'X'] == (b'Y', 'Y')``).  When ranges, costs, several
    candidates, glyphs or retained characters are involved,
    ``has_extended`` is true and the cost-aware matcher is used.
    """

    def __init__(self, char_rules=None, fixed_rules=None, pattern_rules=None,
                 retains=None, glyph_allow=None, has_extended=False):
        self.char_rules = dict(char_rules or {})
        self.fixed_rules = list(fixed_rules or ())
        self.pattern_rules = list(pattern_rules or ())
        self.retains = [tuple(item) for item in (retains or ())]
        self.glyph_allow = dict(glyph_allow or {})
        self.has_extended = has_extended
        self._fixed_by_start = defaultdict(list)
        for rule in self.fixed_rules:
            self._fixed_by_start[rule.start].append(rule)
        self._placed = {}

    def _placed_patterns(self, source_bytes):
        placed = self._placed.get(source_bytes)
        if placed is not None:
            return placed
        placed = defaultdict(list)
        for rule in self.pattern_rules:
            for offset in _occurrences(source_bytes, rule.pattern_bytes):
                placed[offset].append(rule.located(offset))
        self._placed[source_bytes] = placed
        return placed

    def rules_at(self, source_bytes, pos):
        return list(self._fixed_by_start.get(pos, ())) + \
            list(self._placed_patterns(source_bytes).get(pos, ()))

    def is_retained(self, rule):
        return any(rule.covers(start, end) for start, end in self.retains)

    def glyph_blocked(self, rule, decisions):
        if rule.glyph is None:
            return False
        if self.glyph_allow.get(rule.glyph, True) is False:
            return True
        for decision in decisions:
            if decision.glyph != rule.glyph:
                continue
            declared = decision.ranges
            if declared and not any(
                    start < rule.end and end > rule.start
                    for start, end in declared):
                continue
            if not decision.allowed:
                return True
        return False

    # Historical mapping interface -------------------------------------
    def __contains__(self, key):
        return key in self.char_rules

    def __getitem__(self, key):
        return self.char_rules[key]

    def __iter__(self):
        return iter(self.char_rules)

    def __len__(self):
        return len(self.char_rules)

    def get(self, key, default=None):
        return self.char_rules.get(key, default)

    def items(self):
        return self.char_rules.items()

    def keys(self):
        return self.char_rules.keys()

    def values(self):
        return self.char_rules.values()


def _parse_retains(retains):
    result = []
    for retain in retains or ():
        if isinstance(retain, int):
            start, end = retain, retain + 1
        elif isinstance(retain, tuple) and len(retain) == 2:
            start, end = retain
        else:
            raise ApprovalError("Retained ranges are (start, end) pairs.")
        if start < 0 or end <= start:
            raise ApprovalError("Retained ranges must be ordered.")
        result.append((int(start), int(end)))
    return result


def _range_key(key):
    if isinstance(key, int):
        return key, key + 1
    if isinstance(key, tuple):
        if len(key) != 2:
            raise ApprovalError("Byte-range keys must be (start, end) pairs.")
        return int(key[0]), int(key[1])
    return None


def _compile_glyph_allow(glyphs):
    if glyphs is None:
        return {}
    if isinstance(glyphs, dict):
        return {name: bool(allowed) for name, allowed in glyphs.items()}
    allow = {}
    for decision in glyphs:
        allow[decision.glyph] = bool(decision.allowed)
    return allow


def compile_replaces(replaces, retains=None, glyphs=None):
    """Compile an extended replacement approval mapping."""
    char_rules = {}
    fixed_rules = []
    pattern_rules = []
    has_extended = False

    for key, value in replaces.items():
        span = _range_key(key)
        rules = _candidates(value)
        if span is None:
            text = key.decode('utf8') if isinstance(key, bytes) else key
            pattern = text.encode('utf8')
            start, end = 0, len(pattern)
        else:
            start, end = span
            pattern = None

        compiled = [
            ReplaceRule(start, end, spelling, cost, glyph,
                        pattern=pattern is not None,
                        pattern_bytes=pattern)
            for spelling, cost, glyph in rules
        ]
        single = pattern is not None and len(text) == 1
        historical = single and len(compiled) == 1 \
            and compiled[0].cost == 1 and compiled[0].glyph is None
        has_extended = has_extended or not historical \
            or len(compiled) > 1 or any(rule.glyph is not None
                                        for rule in compiled)

        if pattern is not None:
            pattern_rules.extend(compiled)
            if historical:
                rule = compiled[0]
                char_rules[pattern] = (rule.spelling_bytes, rule.spelling)
        else:
            fixed_rules.extend(compiled)

    retains = _parse_retains(retains)
    if retains:
        has_extended = True
    glyph_allow = _compile_glyph_allow(glyphs)
    if glyph_allow:
        has_extended = True
    return CompiledReplaces(char_rules=char_rules, fixed_rules=fixed_rules,
                            pattern_rules=pattern_rules, retains=retains,
                            glyph_allow=glyph_allow,
                            has_extended=has_extended)


def normalize_replaces(replaces):
    if isinstance(replaces, CompiledReplaces):
        return replaces
    return compile_replaces(replaces)


class GlyphDecision(object):
    """A proof-reading decision shared by one old physical glyph."""

    __slots__ = ('glyph', 'ranges', 'allowed')

    def __init__(self, glyph, ranges=(), allowed=False):
        self.glyph = glyph
        self.ranges = tuple(ranges)
        self.allowed = bool(allowed)

    def __repr__(self):
        return "GlyphDecision(%r, ranges=%r, allowed=%r)" % (
            self.glyph, self.ranges, self.allowed)


def glyph_decision(glyph, ranges=(), allowed=False):
    return GlyphDecision(glyph, ranges, allowed)


def _normalize_decisions(decisions):
    result = []
    for item in decisions or ():
        if isinstance(item, GlyphDecision):
            result.append(item)
        elif isinstance(item, dict):
            result.append(GlyphDecision(item.get('glyph'),
                                        item.get('ranges', ()),
                                        item.get('allowed', False)))
        else:
            raise ApprovalError("Glyph decisions must be GlyphDecision "
                                "objects or dictionaries.")
    return result


class SharedGlyphLedger(object):
    """Tracks glyphs already charged across several approval rows."""

    __slots__ = ('charged',)

    def __init__(self, charged=None):
        self.charged = set(charged or ())

    def copy(self):
        return SharedGlyphLedger(self.charged)

    def __contains__(self, glyph):
        return glyph in self.charged


class Witness(object):
    """One cheapest completed path with its edited byte ranges and steps."""

    __slots__ = ('cost', 'ranges', 'steps', 'written', 'glyphs')

    def __init__(self, cost, ranges, steps, written, glyphs):
        self.cost = cost
        self.ranges = tuple(ranges)
        self.steps = tuple(steps)
        self.written = written
        self.glyphs = tuple(glyphs)

    def __repr__(self):
        return "Witness(cost=%r, ranges=%r)" % (self.cost, self.ranges)


class Match(object):
    """
    One real BytesDAWG key reached from an input word.

    ``payloads`` are the key's own stored payload objects and are never
    merged across keys.  ``witnesses`` are the cheapest paths, which may use
    different edited ranges for the same word.
    """

    __slots__ = ('word', 'payloads', 'cost', 'witnesses', 'key_range', 'index',
                 'glyphs')

    def __init__(self, word, payloads, cost, witnesses, key_range, index,
                 glyphs):
        self.word = word
        self.payloads = payloads
        self.cost = cost
        self.witnesses = witnesses
        self.key_range = key_range
        self.index = index
        self.glyphs = glyphs

    def ranges(self):
        return self.witnesses[0].ranges

    def divergences(self):
        """Byte ranges on which the cheapest witnesses still genuinely differ.

        A span qualifies only when it is covered by some witnesses' edited
        ranges but not all of them (or by a different exact span), so a
        fully-agreed cheapest path reports no divergence.
        """
        if len(self.witnesses) < 2:
            return ()
        signatures = [frozenset(witness.ranges) for witness in self.witnesses]
        if all(signature == signatures[0] for signature in signatures):
            return ()
        offsets = {0}
        spans = set()
        for signature in signatures:
            for start, end in signature:
                offsets.add(start)
                offsets.add(end)
                spans.add((start, end))
        points = sorted(offsets)
        differing = []
        for start, end in zip(points, points[1:]):
            if end <= start:
                continue
            covered = [any(a <= start and end <= b for a, b in signature)
                       for signature in signatures]
            if any(covered) and not all(covered):
                differing.append((start, end))
        if not differing:
            differing = sorted(spans)
        merged = [differing[0]]
        for start, end in differing[1:]:
            if start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return tuple(merged)

    def __repr__(self):
        return "Match(word=%r, cost=%r, payloads=%r, ranges=%r)" % (
            self.word, self.cost, self.payloads, self.ranges())


class _Path(object):
    __slots__ = ('cost', 'pos', 'index', 'written', 'ranges', 'steps',
                 'charged', 'order')

    def __init__(self, cost, pos, index, written, ranges, steps, charged,
                 order):
        self.cost = cost
        self.pos = pos
        self.index = index
        self.written = written
        self.ranges = ranges
        self.steps = steps
        self.charged = charged
        self.order = order


def _source_bytes(word):
    if isinstance(word, bytes):
        return word
    return word.encode('utf8')


def _char_steps(source_bytes):
    """Map UTF-8 byte offsets to the end of each following character."""
    steps = {}
    pos = 0
    for char in source_bytes.decode('utf8'):
        steps[pos] = pos + len(char.encode('utf8'))
        pos += len(char.encode('utf8'))
    return steps


def _payload_matches(payload, approved, predicate):
    if predicate is not None:
        return bool(predicate(payload))
    if approved is None:
        return True
    return payload in approved


def _dedupe_steps(steps):
    seen = {}
    for step in steps:
        seen.setdefault(step[0], step)
    return tuple(seen[pos] for pos in sorted(seen))


class Matcher(object):
    """
    Best-first search for complete DAWG words reachable through approved
    replacements.

    The search is lazy: a request for only the first word, or for one named
    hit, never materializes the full edit history before taking the cheapest
    result.  Each state keeps at most ``max_witnesses`` distinct cheapest
    range sets, so heavily overlapping archive spellings do not explode.
    """

    def __init__(self, owner, compiled, max_witnesses=DEFAULT_MAX_WITNESSES):
        self.owner = owner
        self.compiled = compiled
        self.max_witnesses = max_witnesses

    def search(self, word, decisions=(), approved=None, predicate=None,
               first=False, match_word=None, ledger=None, order_start=1):
        source_bytes = _source_bytes(word)
        char_end = _char_steps(source_bytes)
        total = len(source_bytes)
        decisions = _normalize_decisions(decisions)
        charged = frozenset(ledger.charged if ledger is not None else ())

        root = self.owner.dct.ROOT
        heap = []
        counter = [order_start]

        def push(path):
            heapq.heappush(heap, (path.cost, counter[0], path))
            counter[0] += 1

        push(_Path(0, 0, root, b"", (), (), charged, counter[0]))
        counter[0] += 1

        state_costs = {}
        state_signatures = defaultdict(set)
        accepted = {}
        stop_cost = None

        while heap:
            cost, _, path = heapq.heappop(heap)
            if path.pos > total:
                continue
            if stop_cost is not None and cost > stop_cost:
                break

            if path.pos == total:
                payloads = self.owner._payloads_for_index(path.index)
                payloads = [payload for payload in payloads
                            if _payload_matches(payload, approved, predicate)]
                if payloads:
                    text = path.written.decode('utf8')
                    if match_word is not None and text != match_word:
                        continue
                    signature = path.ranges
                    entry = accepted.get(text)
                    if entry is None:
                        accepted[text] = {
                            'payloads': list(payloads),
                            'cost': cost,
                            'witnesses': [Witness(cost, signature, path.steps,
                                                  text, path.charged)],
                            'index': path.index,
                            'order': path.order,
                            'key_range': (0, total),
                        }
                        if stop_cost is None and (first or match_word is not None):
                            stop_cost = cost
                    elif cost == entry['cost'] \
                            and len(entry['witnesses']) < self.max_witnesses \
                            and signature not in [w.ranges for w in
                                                  entry['witnesses']]:
                        entry['witnesses'].append(
                            Witness(cost, signature, path.steps, text,
                                    path.charged))
                continue

            state = (path.pos, path.index, path.charged)
            previous = state_costs.get(state)
            if previous is not None and previous < cost:
                continue
            if previous == cost and path.ranges in state_signatures[state]:
                continue
            if len(state_signatures[state]) >= self.max_witnesses:
                continue
            state_costs[state] = cost
            state_signatures[state].add(path.ranges)

            for nxt in self._expand(source_bytes, char_end, path, decisions):
                push(nxt)

        result = self._finish(accepted)
        if ledger is not None:
            for entry in accepted.values():
                for witness in entry['witnesses']:
                    ledger.charged.update(witness.glyphs)
        return result

    def _expand(self, source_bytes, char_end, path, decisions):
        pos = path.pos
        next_char = char_end.get(pos)
        compiled = self.compiled

        literal_index = None
        if next_char is not None:
            literal_index = self.owner.dct.follow_bytes(
                source_bytes[pos:next_char], path.index)
        if literal_index is not None:
            yield _Path(path.cost, next_char, literal_index,
                        path.written + source_bytes[pos:next_char],
                        path.ranges,
                        _dedupe_steps(path.steps + ((pos, next_char, "", 0,
                                                     True, None),)),
                        path.charged, path.order + 1)

        for rule in compiled.rules_at(source_bytes, pos):
            if rule.end > len(source_bytes) or rule.end <= pos:
                continue
            if compiled.is_retained(rule):
                continue
            if compiled.glyph_blocked(rule, decisions):
                continue
            next_index = self.owner.dct.follow_bytes(rule.spelling_bytes,
                                                     path.index)
            if next_index is None:
                continue
            charge = rule.cost
            charged = path.charged
            if rule.glyph is not None:
                if rule.glyph in charged:
                    charge = 0
                else:
                    charged = charged | {rule.glyph}
            written = path.written + rule.spelling_bytes
            ranges = path.ranges + ((rule.start, rule.end),)
            steps = _dedupe_steps(path.steps + ((rule.start, rule.end,
                                                 rule.spelling, charge,
                                                 False, rule.glyph),))
            yield _Path(path.cost + charge, rule.end, next_index, written,
                        ranges, steps, charged, path.order + 1)

    @staticmethod
    def _finish(accepted):
        matches = []
        for text, entry in accepted.items():
            key_range = entry.get('key_range')
            if key_range is None:
                key_range = (0, None)
            matches.append(Match(
                text, entry['payloads'], entry['cost'], entry['witnesses'],
                key_range, entry['index'],
                sorted(entry['witnesses'][0].glyphs)))
        matches.sort(key=lambda match: (match.cost, match.word.encode('utf8')))
        return matches


class BatchJob(object):
    """
    One approval row in a batch.

    ``word`` is the original; ``approved`` is the set of payloads this row may
    deliver; ``decisions`` declares shared-glyph choices; ``match_word`` pins
    an exact in-library word; ``fallbacks`` are alternative rows tried if this
    row is unsatisfiable under the batch's shared-glyph decisions.
    """

    __slots__ = ('word', 'approved', 'predicate', 'match_word', 'decisions',
                 'fallbacks', 'label', 'replaces')

    def __init__(self, word, approved=None, predicate=None, match_word=None,
                 decisions=(), fallbacks=(), label=None, replaces=None):
        self.word = word
        self.approved = approved
        self.predicate = predicate
        self.match_word = match_word
        self.decisions = tuple(decisions)
        self.fallbacks = tuple(fallbacks)
        self.label = label
        self.replaces = replaces


class BatchEntry(object):
    """A delivered word with every real payload contributed by the batch."""

    __slots__ = ('word', 'payloads', 'cost', 'witnesses', 'contributors',
                 'divergences')

    def __init__(self, word, payloads, cost, witnesses, contributors,
                 divergences):
        self.word = word
        self.payloads = payloads
        self.cost = cost
        self.witnesses = witnesses
        self.contributors = contributors
        self.divergences = divergences

    def ranges_for(self, label):
        ranges = []
        for witness, source, _ in self.witnesses:
            if source == label:
                ranges.extend(witness.ranges)
        return tuple(ranges)

    def __repr__(self):
        return "BatchEntry(word=%r, payloads=%r, cost=%r)" % (
            self.word, self.payloads, self.cost)


class BatchConflict(Exception):
    """A shared glyph was asked to be both replaced and retained."""

    def __init__(self, glyph, jobs):
        self.glyph = glyph
        self.jobs = tuple(jobs)
        Exception.__init__(
            self, "Shared glyph %r has contradictory decisions in jobs %r"
            % (glyph, self.jobs))


def _collect_decisions(jobs):
    """Map glyph -> {job_position: allowed} for every declared decision."""
    by_glyph = defaultdict(dict)
    for position, job in enumerate(jobs):
        for decision in _normalize_decisions(job.decisions):
            previous = by_glyph[decision.glyph].get(position)
            if previous is not None and previous != decision.allowed:
                raise BatchConflict(decision.glyph, (position,))
            by_glyph[decision.glyph][position] = decision.allowed
    return by_glyph


def detect_glyph_conflict(jobs):
    """Return ``(glyph, positions)`` for the first shared-glyph conflict."""
    by_glyph = _collect_decisions(jobs)
    for glyph, choices in sorted(by_glyph.items()):
        if len(set(choices.values())) > 1:
            return glyph, tuple(sorted(choices))
    return None


def _shared_choices(jobs, overrides=None):
    """Return one decision per declared glyph.

    ``overrides`` maps job position -> replacement job used when a row falls
    back, so a fallback that retains the glyph can restore a single choice.
    Raise :class:`BatchConflict` when the rows still disagree.
    """
    overrides = overrides or {}
    by_glyph = _collect_decisions(
        [overrides.get(position, job) for position, job in enumerate(jobs)])
    for glyph, choices in by_glyph.items():
        if len(set(choices.values())) > 1:
            raise BatchConflict(glyph, tuple(sorted(choices)))
    return [GlyphDecision(glyph, allowed=next(iter(choices.values())))
            for glyph, choices in sorted(by_glyph.items())]


class Batcher(object):
    """
    Runs approval rows against one DAWG with a shared glyph ledger.

    Rows sharing a declared glyph must make the same allowed/retained choice.
    A glyph already charged by another row is free for later rows, while every
    row still reports the original byte range it edited.  If a row cannot find
    its approved payload under the shared choice, its ``fallbacks`` are tried;
    when none can be satisfied the batch raises :class:`BatchConflict`.
    """

    def __init__(self, owner, compiled, max_witnesses=DEFAULT_MAX_WITNESSES):
        self.owner = owner
        self.compiled = compiled
        self.max_witnesses = max_witnesses

    def _search(self, job, decisions):
        compiled = job.replaces
        if compiled is None:
            compiled = self.compiled
        else:
            compiled = normalize_replaces(compiled)
        return Matcher(self.owner, compiled, self.max_witnesses).search(
            job.word, decisions=decisions, approved=job.approved,
            predicate=job.predicate, first=job.match_word is None,
            match_word=job.match_word)

    def _resolve(self, jobs, overrides):
        """Pick one satisfiable candidate per row, jointly honouring glyphs.

        Rows may offer ``fallbacks``; every combination is small in practice,
        so the resolver tries combinations in order and returns the first in
        which the shared-glyph choices are consistent and each row finds an
        approved payload.
        """
        base = dict(overrides)
        options = [[job] + list(job.fallbacks) for job in jobs]

        def combine(prefix, position):
            if position == len(options):
                yield list(prefix)
                return
            for option in options[position]:
                prefix.append(option)
                for result in combine(prefix, position + 1):
                    yield result
                prefix.pop()

        last_problem = None
        for combination in combine([], 0):
            overridden = dict(base)
            for position, candidate in enumerate(combination):
                overridden[position] = candidate
            try:
                choices = _shared_choices(jobs, overridden)
            except BatchConflict as conflict:
                last_problem = conflict
                continue
            resolved = []
            for position, candidate in enumerate(combination):
                matches = self._search(candidate, choices)
                if not matches:
                    resolved = None
                    break
                resolved.append((candidate, matches))
            if resolved is not None:
                return resolved, choices

        problem = detect_glyph_conflict(jobs)
        if problem is not None:
            raise BatchConflict(problem[0], problem[1])
        if last_problem is not None:
            raise last_problem
        raise BatchConflict(None, ())

    def match(self, jobs, ledger=None):
        jobs = list(jobs)
        ledger = ledger or SharedGlyphLedger()
        resolved, decisions = self._resolve(jobs, {})

        entries = {}
        for (job, matches) in resolved:
            label = job.label
            for match in matches:
                entry = entries.get(match.word)
                if entry is None:
                    entry = {'word': match.word, 'payloads': [],
                             'cost': match.cost, 'witnesses': []}
                    entries[match.word] = entry
                else:
                    entry['cost'] = min(entry['cost'], match.cost)
                for payload in match.payloads:
                    if payload not in entry['payloads']:
                        entry['payloads'].append(payload)
                for witness in match.witnesses:
                    charge = 0
                    for start, end, spelling, step_cost, literal, glyph in \
                            witness.steps:
                        if literal:
                            continue
                        if glyph is not None and glyph in ledger.charged:
                            continue
                        charge += step_cost
                    entry['witnesses'].append((witness, label, charge))
                    ledger.charged.update(witness.glyphs)

        result = []
        for word in sorted(entries, key=lambda text: (
                entries[text]['cost'], text.encode('utf8'))):
            entry = entries[word]
            signatures = [witness.ranges for witness, _, _ in
                          entry['witnesses']]
            divergences = ()
            if len({signature for signature in signatures}) > 1:
                divergences = tuple(sorted({span for signature in signatures
                                            for span in signature}))
            result.append(BatchEntry(
                word, entry['payloads'], entry['cost'], entry['witnesses'],
                tuple(label for _, label, _ in entry['witnesses']),
                divergences))
        return result
