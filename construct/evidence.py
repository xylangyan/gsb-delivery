"""
Partial-evidence querying over Construct formats.

A format registry (:class:`EvidenceFormat`) wraps an ordinary Construct
structure together with per-field access rules and the relations between
fields. Original bytes live in cold storage and can only be observed through
:class:`StorageBlock` objects, each fetched once for a fixed fee. An
:class:`EvidenceStore` holds the bytes fetched so far, answers which fields
and which format variants are already confirmed, and — via
:class:`FetchPlanner` — advises the duty officer which block to fetch next so
that the worst-case total fee needed to settle every still-open question is
kept minimal.

Only the constructs needed for fixed-length fields, fixed-length channel
arrays, header-driven region selection, and equality relations are
understood. Relations and the allowed values of every unknown field are
taken from the registry, never guessed.
"""

import itertools

from construct.core import Check, ConstructError, Struct, evaluate
from construct.lib.containers import Container


class EvidenceError(ConstructError):
    pass


# ---------------------------------------------------------------------------
# storage side
# ---------------------------------------------------------------------------

class StorageBlock:
    r"""
    A cold-storage block: a contiguous byte range that can only be fetched
    whole for a fixed fee.

    :param name: identifier shown to the duty officer
    :param start: first byte offset covered by the block
    :param end: one-past-last byte offset covered by the block
    :param fee: fee charged each time the block is fetched
    :param available: whether the block is currently open for fetching
    """

    def __init__(self, name, start, end, fee, available=True):
        if end <= start:
            raise EvidenceError("block %r must cover at least one byte" % name)
        self.name = name
        self.start = start
        self.end = end
        self.fee = fee
        self.available = available

    def covers(self, offset):
        return self.start <= offset < self.end

    def __repr__(self):
        state = "" if self.available else " +closed"
        return "<StorageBlock %s [%d,%d) fee=%d%s>" % (
            self.name, self.start, self.end, self.fee, state)


class ColdStorage:
    r"""
    Holds the complete original bytes and the blocks they are split into.

    Blocks may overlap; fetching one block never changes the bytes, and
    evidence obtained earlier stays valid when another block covering the
    same offsets is fetched later. Reading offsets that no available block
    covers is refused up front, so unauthorized ranges can never be read
    from the original.
    """

    def __init__(self, data, blocks):
        self.data = bytes(data)
        self.blocks = list(blocks)

    def block(self, name):
        for block in self.blocks:
            if block.name == name:
                return block
        raise EvidenceError("unknown block %r" % name)

    def fetch(self, block):
        if not block.available:
            raise EvidenceError("block %r is not open for fetching" % block.name)
        return self.data[block.start:block.end]


# ---------------------------------------------------------------------------
# registry side
# ---------------------------------------------------------------------------

class EvidenceField:
    r"""
    Registry entry for one scalar field or one fixed-length channel array.

    Each entry records the byte offsets of the field inside the original
    layout and the values an unknown byte is allowed to take. Entries also
    carry the Construct used for full-document parsing, so the very same
    original bytes can be fed back into Construct.

    :param name: field path, unique inside the registry (``"K"`` or
        ``"X0"`` style; array elements are addressed as ``"X0[3]"``)
    :param offsets: byte offset, or list of byte offsets for an array
    :param allowed: collection of legal byte values
    :param construct: Construct parsing this field's bytes in isolation
    :param array: whether the field is a fixed-length channel array even
        when it has a single element
    """

    def __init__(self, name, offsets, allowed, construct, array=False):
        if isinstance(offsets, int):
            offsets = [offsets]
        else:
            offsets = list(offsets)
        if not offsets:
            raise EvidenceError("field %r covers no bytes" % name)
        self.name = name
        self.offsets = offsets
        self.allowed = tuple(sorted(allowed))
        self.construct = construct
        self.array = array

    @property
    def is_array(self):
        return self.array

    def element_name(self, index):
        return "%s[%d]" % (self.name, index) if self.is_array else self.name


class EvidenceRelation:
    r"""
    An equality relation between field paths, optionally guarded by a
    predicate over the evidence context.

    Paths may address whole arrays (``"X0" == "K"`` compares element by
    element) or scalar elements (``"X0[2]" == "K[2]"``). ``guard`` is a
    context lambda in the usual Construct style; the relation only applies
    while it evaluates true. ``guard_fields`` names the fields the guard
    reads, so supporting byte ranges can be reported. Relations and
    allowed values come from the registry; nothing is inferred.
    """

    def __init__(self, left, op, right, guard=None, guard_fields=()):
        if op not in ("==", "!="):
            raise EvidenceError("unsupported relation operator %r" % op)
        self.left = left
        self.op = op
        self.right = right
        self.guard = guard
        self.guard_fields = tuple(guard_fields)

    def applies(self, context):
        if self.guard is None:
            return True
        try:
            return bool(evaluate(self.guard, context))
        except (KeyError, AttributeError, TypeError):
            return True

    def to_check(self, format):
        """Render the relation as a Construct Check over a full document."""
        relation = self

        def condition(ctx):
            if not relation.applies(ctx):
                return True
            left = format.resolve_path(relation.left, ctx)
            right = format.resolve_path(relation.right, ctx)
            if not isinstance(left, list):
                left, right = [left], [right]
            return all(relation.op == "==" and lv == rv
                       or relation.op == "!=" and lv != rv
                       for lv, rv in zip(left, right))

        return Check(condition)


class EvidenceVariant:
    r"""
    A named format variant (for example the two卷 standards) together with
    the relations that must hold for it to remain possible.
    """

    def __init__(self, name, relations):
        self.name = name
        self.relations = list(relations)


class EvidenceFormat:
    r"""
    The format registry: a Construct structure plus evidence metadata.

    :param name: format name
    :param construct: full Construct used for complete-document
        parse/build validation of the shared layout and field domains
    :param fields: iterable of :class:`EvidenceField`
    :param variants: iterable of :class:`EvidenceVariant`
    """

    def __init__(self, name, construct, fields, variants):
        self.name = name
        self.construct = construct
        self.fields = {}
        for field in fields:
            if field.name in self.fields:
                raise EvidenceError("duplicate field %r" % field.name)
            self.fields[field.name] = field
        self.variants = {v.name: v for v in variants}
        if not self.variants:
            raise EvidenceError("at least one variant is required")
        lengths = {len(field.offsets) for field in self.fields.values()
                   if field.is_array}
        self.channel_count = next(iter(lengths)) if lengths else 0
        for field in self.fields.values():
            if field.is_array and len(field.offsets) != self.channel_count:
                raise EvidenceError(
                    "array field %r does not share the channel count" % field.name)

    # -- layout helpers ----------------------------------------------------

    def layout_size(self):
        return max(field.offsets[-1] + 1
                   for field in self.fields.values())

    def field_at(self, offset):
        for field in self.fields.values():
            if offset in field.offsets:
                return field
        return None

    def key_at(self, offset):
        field = self.field_at(offset)
        if field is None:
            return None
        return field.element_name(field.offsets.index(offset))

    def split_path(self, path):
        """Split ``X0[2]`` into ``('X0', 2)`` and ``K`` into ``('K', None)``."""
        if path.endswith("]") and "[" in path:
            head, rest = path[:-1].split("[", 1)
            return head, int(rest)
        return path, None

    def resolve_path(self, path, context):
        head, index = self.split_path(path)
        value = context[head]
        if index is not None:
            return value[index]
        return value

    def path_offsets(self, path):
        head, index = self.split_path(path)
        field = self.fields[head]
        if field.is_array and index is None:
            return tuple(field.offsets)
        if field.is_array:
            return (field.offsets[index],)
        return tuple(field.offsets)

    def values_for(self, path, observed):
        """Observed values of a path as a list; None marks an unread byte."""
        head, index = self.split_path(path)
        field = self.fields[head]
        if field.is_array:
            if index is not None:
                return [observed.get(field.element_name(index))]
            return [observed.get(field.element_name(i))
                    for i in range(len(field.offsets))]
        return [observed.get(field.name)]

    def construct_for_variant(self, variant_name):
        """The full layout Construct with one variant's relations as Checks."""
        variant = self.variants[variant_name]
        checks = [relation.to_check(self) for relation in variant.relations]
        return Struct(*self.construct.subcons, *checks)


class EvidenceStore:
    r"""
    Accumulates fetched bytes against a registry and answers queries.

    The store is the single stateful object a duty officer talks to while
    waiting for copies. Every fetch is recorded with its fee, observed
    bytes are validated against the registry's allowed values, and all
    conclusions are recomputed from the current evidence only.
    """

    def __init__(self, format, storage):
        self.format = format
        self.storage = storage
        self.observed = {}
        self.evidence = []
        self.spent = 0
        self.signoffs = []

    # -- ingestion ---------------------------------------------------------

    def observe(self, key, value, record=None):
        """Register a byte already known outside cold storage (no fee)."""
        self._ingest(key, value, record)

    def fetch(self, block_name):
        r"""
        Fetch one block by name, charge its fee, and ingest every covered
        field byte. Re-fetching a block charges again but yields no new
        evidence. Values outside the registry's allowed values raise
        EvidenceError.
        """
        block = self.storage.block(block_name)
        data = self.storage.fetch(block)
        self.spent += block.fee
        record = EvidenceRecord(block, data, self.spent)
        self.evidence.append(record)
        for offset in range(block.start, block.end):
            key = self.format.key_at(offset)
            if key is not None:
                self._ingest(key, data[offset - block.start], record)
        return record

    def _ingest(self, key, value, record):
        head, _ = self.format.split_path(key)
        field = self.format.fields[head]
        if value not in field.allowed:
            raise EvidenceError(
                "byte %r at %s is not an allowed value %s"
                % (value, key, field.allowed))
        previous = self.observed.get(key)
        if previous is not None and previous != value:
            raise EvidenceError(
                "conflicting reads for %s: %s then %s"
                % (key, previous, value))
        if previous is None:
            self.observed[key] = value
            if record is not None:
                record.fields[key] = value

    # -- field-level answers ----------------------------------------------

    def confirmed_fields(self):
        r"""
        Fields whose value can be handed in now, mapped to the value and
        the byte offsets supporting it.
        """
        out = Container()
        for key, value in self.observed.items():
            out[key] = Container(value=value, offsets=self.support(key))
        return out

    def support(self, key):
        """Byte offsets backing one observed field element."""
        if key not in self.observed:
            return ()
        head, index = self.format.split_path(key)
        field = self.format.fields[head]
        if field.is_array:
            return (field.offsets[index],)
        return tuple(field.offsets)

    def context(self, observed=None):
        observed = self.observed if observed is None else observed
        context = Container()
        for field in self.format.fields.values():
            if field.is_array:
                context[field.name] = [
                    observed.get(field.element_name(i))
                    for i in range(len(field.offsets))]
            else:
                context[field.name] = observed.get(field.name)
        return context

    # -- variant evaluation ------------------------------------------------

    def solver(self):
        """A constraint solver over this store's current evidence."""
        return FetchPlanner(self)

    def evaluate_variants(self):
        r"""
        Re-evaluate every variant against the current evidence.

        A variant stays possible while some assignment of the unread
        allowed values satisfies every active relation; it is confirmed
        once no other variant can still be completed. This lets evidence
        rule out a variant through a transitive contradiction even when
        some operand bytes (for example K) have not been fetched.
        """
        solver = self.solver()
        feasible = {name: solver.feasible(name)
                    for name in self.format.variants}
        surviving = [name for name, ok in feasible.items() if ok]
        verdicts = Container()
        for name, possible in feasible.items():
            active = tuple(
                relation for relation in self.format.variants[name].relations
                if relation.applies(self.context()))
            failures = tuple(
                relation for relation in active
                if self._relation_status(relation, self.observed) == "fail")
            undecided = tuple(
                relation for relation in active
                if self._relation_status(relation, self.observed) == "unknown")
            verdicts[name] = VariantVerdict(
                name, possible, possible and len(surviving) == 1,
                failures, undecided)
        return verdicts

    def possible_variants(self):
        return [name for name, verdict in self.evaluate_variants().items()
                if verdict.possible]

    def _relation_status(self, relation, observed):
        left = self.format.values_for(relation.left, observed)
        right = self.format.values_for(relation.right, observed)
        saw_unknown = False
        for left_value, right_value in zip(left, right):
            if left_value is None or right_value is None:
                saw_unknown = True
                continue
            holds = (left_value == right_value if relation.op == "=="
                     else left_value != right_value)
            if not holds:
                return "fail"
        return "unknown" if saw_unknown else "hold"

    def verdict_support(self, variant_name):
        r"""
        Observed byte offsets supporting the verdict on a variant: the
        guard bytes and every observed operand of its active relations.
        """
        context = self.context()
        offsets = set()
        for relation in self.format.variants[variant_name].relations:
            for guard_name in relation.guard_fields:
                guard_field = self.format.fields[guard_name]
                if guard_field.is_array:
                    offsets.update(offset for i, offset in enumerate(guard_field.offsets)
                                   if guard_field.element_name(i) in self.observed)
                elif guard_field.name in self.observed:
                    offsets.update(guard_field.offsets)
            if not relation.applies(context):
                continue
            for path in (relation.left, relation.right):
                head, index = self.format.split_path(path)
                field = self.format.fields[head]
                if field.is_array and index is None:
                    offsets.update(offset for i, offset in enumerate(field.offsets)
                                   if field.element_name(i) in self.observed)
                else:
                    key = field.element_name(index) if field.is_array else field.name
                    if key in self.observed:
                        offsets.update(self.format.path_offsets(path))
        return tuple(sorted(offsets))

    def failure_evidence(self, variant_name):
        r"""
        Observed byte ranges contradicting a variant, so the duty officer
        can show why every variant has failed. Only offsets actually
        observed are reported; a contradiction can be transitive (no
        single relation fails outright), in which case every observed
        operand of the active relations is returned.
        """
        context = self.context()
        offsets = set()
        for relation in self.format.variants[variant_name].relations:
            if not relation.applies(context):
                continue
            for path in (relation.left, relation.right):
                for offset in self.format.path_offsets(path):
                    key = self.format.key_at(offset)
                    if key in self.observed:
                        offsets.add(offset)
        return tuple(sorted(offsets))

    # -- sign-offs and later conflicts ------------------------------------

    def signoff(self, variant_name):
        r"""
        Sign off a conclusion on the current evidence. The snapshot keeps
        both the observed bytes and the values forced (inferred) by the
        variant, and can be re-audited later even if newer evidence
        contradicts the reading in use.
        """
        verdict = self.evaluate_variants()[variant_name]
        if not verdict.possible:
            raise EvidenceError("variant %r already contradicted" % variant_name)
        _, assignments = self.completion(variant_name)
        inferred = self.forced_values(variant_name)
        record = Signoff(variant_name, dict(self.observed), inferred,
                         self.spent, len(self.evidence))
        self.signoffs.append(record)
        return record

    def audit_signoff(self, signoff):
        """Re-check a sign-off against exactly the evidence it was signed on."""
        merged = dict(signoff.observed)
        context = self.context(merged)
        variant = self.format.variants[signoff.variant]
        failures = [relation for relation in variant.relations
                    if relation.applies(context)
                    and self._relation_status(relation, merged) == "fail"]
        return SignoffAudit(signoff, not failures)

    def conflicts(self):
        r"""
        New evidence conflicting with readings already signed off. Signed
        observed values and values inferred at signing are both checked
        against the bytes currently in hand.
        """
        out = []
        for signoff in self.signoffs:
            snapshots = list(signoff.observed.items())
            snapshots += ((key, value) for key, value in signoff.inferred.items())
            for key, signed_value in snapshots:
                current = self.observed.get(key)
                if current is not None and current != signed_value:
                    out.append(Container(variant=signoff.variant, field=key,
                                         signed=signed_value, current=current,
                                         inferred=key in signoff.inferred))
        return out

    # -- Construct round-trip over the same original bytes ----------------

    def forced_values(self, variant_name):
        r"""
        Values forced by the evidence plus one possible variant: keys that
        take the same value in every feasible completion. Unconstrained
        spare bytes (for example the unused X/Y pair) are not reported.
        """
        solver = self.solver()
        pinned = dict(self.observed)
        variant = self.format.variants[variant_name]
        scenarios = []
        for header in solver._header_options(pinned):
            context = solver._guard_context(header)
            per_channel = {}
            for channel in range(self.format.channel_count):
                feasible = []
                for assignment in solver._channel_assignments(channel):
                    if any(key in pinned and assignment[key] != pinned[key]
                           for key in assignment):
                        continue
                    if all(solver._relation_holds(relation, channel,
                                                  assignment, header)
                           for relation in variant.relations
                           if relation.applies(context)):
                        feasible.append(assignment)
                if not feasible:
                    break
                per_channel[channel] = feasible
            else:
                scenarios.append((header, per_channel))
        forced = {}
        for field in self.format.fields.values():
            if not field.is_array:
                if field.name in pinned:
                    continue
                values = {header[field.name] for header, _ in scenarios}
                if len(values) == 1:
                    forced[field.name] = values.pop()
        for channel in range(self.format.channel_count):
            for field in self.format.fields.values():
                if not field.is_array:
                    continue
                key = field.element_name(channel)
                if key in pinned:
                    continue
                values = {assignment[key]
                          for _, per_channel in scenarios
                          for assignment in per_channel[channel]}
                if len(values) == 1:
                    forced[key] = values.pop()
        return forced

    def completion(self, variant_name):
        r"""
        Build a full document consistent with both the observed bytes and
        one still-possible variant, so the same original bytes can be sent
        through the complete Construct parser for validation. Unknown
        bytes take the first allowed value that satisfies the variant.
        """
        if variant_name not in self.possible_variants():
            raise EvidenceError(
                "variant %r is not possible under current evidence"
                % variant_name)
        assignments = dict(self.observed)
        variant = self.format.variants[variant_name]
        for relation in variant.relations:
            self._satisfy(relation, assignments)
        for field in self.format.fields.values():
            for i in range(len(field.offsets)):
                assignments.setdefault(field.element_name(i),
                                       field.allowed[0])
        data = bytearray(self.format.layout_size())
        obj = Container()
        for field in self.format.fields.values():
            if field.is_array:
                values = [assignments[field.element_name(i)]
                          for i in range(len(field.offsets))]
                obj[field.name] = values
                for offset, value in zip(field.offsets, values):
                    data[offset] = value
            else:
                value = assignments[field.name]
                obj[field.name] = value
                for offset in field.offsets:
                    data[offset] = value
        return bytes(data), obj

    def _satisfy(self, relation, assignments):
        context = self.context(assignments)
        if not relation.applies(context):
            return
        left = self._path_slots(relation.left, assignments)
        right = self._path_slots(relation.right, assignments)
        for left_slot, right_slot in zip(left, right):
            self._pair(relation, left_slot, right_slot, assignments)

    def _pair(self, relation, left_slot, right_slot, assignments):
        if relation.op == "==":
            if left_slot.value is not None and right_slot.value is not None:
                return
            if left_slot.value is not None:
                self._assign(right_slot, left_slot.value, assignments)
            elif right_slot.value is not None:
                self._assign(left_slot, right_slot.value, assignments)
            else:
                shared = set(left_slot.field.allowed) & set(right_slot.field.allowed)
                if not shared:
                    raise EvidenceError("variants share no allowed value")
                value = sorted(shared)[0]
                self._assign(left_slot, value, assignments)
                self._assign(right_slot, value, assignments)
        else:
            if left_slot.value is None:
                self._assign(left_slot, left_slot.field.allowed[0], assignments)
            candidate = next(value for value in right_slot.field.allowed
                             if value != left_slot.value)
            if right_slot.value is None:
                self._assign(right_slot, candidate, assignments)

    def _assign(self, slot, value, assignments):
        if value not in slot.field.allowed:
            raise EvidenceError(
                "variant cannot be completed: %r not allowed for %s"
                % (value, slot.field.name))
        assignments[slot.key] = value

    def _path_slots(self, path, assignments):
        head, index = self.format.split_path(path)
        field = self.format.fields[head]
        if field.is_array and index is None:
            return [_Slot(field, field.element_name(i),
                          assignments.get(field.element_name(i)))
                    for i in range(len(field.offsets))]
        key = field.element_name(index) if field.is_array else field.name
        return [_Slot(field, key, assignments.get(key))]

    def parse_completion(self, variant_name):
        r"""
        Complete Construct parse of a possible completion, including the
        variant's own relation Checks, proving the reading survives the
        full layout and field validation.
        """
        data, _ = self.completion(variant_name)
        construct = self.format.construct_for_variant(variant_name)
        return construct.parse(data)


class _Slot:
    def __init__(self, field, key, value):
        self.field = field
        self.key = key
        self.value = value


class EvidenceRecord:
    def __init__(self, block, data, cumulative_fee):
        self.block = block
        self.data = bytes(data)
        self.fee = block.fee
        self.cumulative_fee = cumulative_fee
        self.fields = {}

    def __repr__(self):
        return "<EvidenceRecord %s fee=%d fields=%s>" % (
            self.block.name, self.fee, sorted(self.fields))


class VariantVerdict:
    def __init__(self, name, possible, confirmed, failures, undecided):
        self.variant = name
        self.possible = possible
        self.confirmed = confirmed
        self.failures = failures
        self.undecided = undecided

    def __repr__(self):
        state = "confirmed" if self.confirmed else (
            "possible" if self.possible else "contradicted")
        return "<VariantVerdict %s %s>" % (self.variant, state)


class Signoff:
    def __init__(self, variant, observed, inferred, spent, record_count):
        self.variant = variant
        self.observed = observed
        self.inferred = inferred
        self.spent = spent
        self.record_count = record_count


class SignoffAudit:
    def __init__(self, signoff, still_holds):
        self.signoff = signoff
        self.still_holds = still_holds


# ---------------------------------------------------------------------------
# fetch planning
# ---------------------------------------------------------------------------
class FetchPlanner:
    r"""
    Computes the minimum worst-case fee needed to settle which variant the
    reel uses, and recommends the next block.

    The decision tree is evaluated over canonical evidence patterns.
    Header scalars (for example R) are carried as concrete values once
    revealed. For the fixed-length channel arrays, only equality and
    inequality facts matter: with binary allowed values and ``==``/``!=``
    relations, each channel is fully described by the partition of its
    revealed field bytes into two value groups, canonicalized by first
    appearance so swapping 0 and 1 does not create phantom states. A
    block reveals whole regions on every channel at once, and channels
    are otherwise independent, so a state is just the set of distinct
    canonical per-channel patterns actually present — independent of the
    channel count, and far smaller than a 2^64 case split. A variant
    survives only while it holds on every distinct pattern. Feasibility
    is solved per channel against the same registry relations and allowed
    values, and the memoized minimax search charges every actual fetch,
    never offers a closed block, and reuses evidence when blocks overlap.
    """

    def __init__(self, store):
        self.store = store
        self.format = store.format
        self.storage = store.storage
        self._memo = {}

    # -- public API --------------------------------------------------------

    def worst_case_fee(self):
        r"""
        Minimum worst-case additional fee, from the current evidence, that
        guarantees the variant is confirmed or every candidate is
        contradicted. Zero means the question is settled, or that no
        relevant block is currently open for fetching.
        """
        state = self._initial_state()
        return self._search(*state)[0]

    def recommend(self):
        """The block to fetch next, or None when settled or nothing is open."""
        state = self._initial_state()
        return self._search(*state)[1]

    def relevant_blocks(self):
        """Open blocks covering at least one still-needed, unread byte."""
        scalars, regions, _ = self._initial_state()
        revealed = {name for name, _ in scalars} | {
            field.element_name(channel)
            for name in regions
            for field in (self.format.fields[name],)
            for channel in range(len(field.offsets))}
        needed = set()
        for variant in self.format.variants.values():
            for relation in variant.relations:
                for path in (relation.left, relation.right):
                    self._collect_keys(path, needed)
                for guard_name in relation.guard_fields:
                    self._collect_keys(guard_name, needed)
        return [block for block in self.storage.blocks
                if block.available and any(
                    self.format.key_at(offset) in needed
                    and self.format.key_at(offset) not in revealed
                    for offset in range(block.start, block.end))]

    # -- concrete feasibility over the evidence in hand -------------------

    def feasible(self, variant_name):
        """Whether one variant can still be completed under the evidence."""
        pinned = self.store.observed
        variant = self.format.variants[variant_name]
        for header in self._header_options(pinned):
            context = self._guard_context(header)
            for channel in range(self.format.channel_count):
                if not self._channel_feasible(variant, channel,
                                              header, context, pinned):
                    break
            else:
                return True
        return False

    def _channel_feasible(self, variant, channel, header, context, pinned):
        for assignment in self._channel_assignments(channel):
            if any(key in pinned and assignment[key] != pinned[key]
                   for key in assignment):
                continue
            if all(self._relation_holds(relation, channel, assignment, header)
                   for relation in variant.relations
                   if relation.applies(context)):
                return True
        return False

    # -- canonical per-channel patterns -----------------------------------

    def _initial_state(self):
        pinned = self.store.observed
        scalars = tuple(sorted(
            (name, pinned[name]) for name, field in self.format.fields.items()
            if not field.is_array and name in pinned))
        array_fields = [field for field in self.format.fields.values()
                        if field.is_array]
        regions = frozenset(
            field.name for field in array_fields
            if field.element_name(0) in pinned)
        if not array_fields or not regions:
            return scalars, regions, frozenset()
        root_pattern = self._canonical({
            field.name: pinned[field.element_name(0)]
            for field in array_fields
            if field.element_name(0) in pinned})
        return scalars, regions, frozenset({root_pattern})

    def _canonical(self, region_bits):
        """Map region bits to a first-appearance group tuple."""
        labels = {}
        next_label = 0
        groups = []
        for region in sorted(region_bits):
            bit = region_bits[region]
            if bit not in labels:
                labels[bit] = next_label
                next_label += 1
            groups.append((region, labels[bit]))
        return tuple(groups)

    def _pattern_bits(self, pattern):
        """Representative region bits for a canonical pattern."""
        return dict(pattern)

    def _extend_pattern(self, pattern, new_regions):
        """All canonical patterns reachable by revealing new region bytes."""
        base = self._pattern_bits(pattern)
        results = set()
        for values in itertools.product(
                *(self.format.fields[name].allowed
                  for name in sorted(new_regions))):
            concrete = dict(base)
            concrete.update(zip(sorted(new_regions), values))
            results.add(self._canonical(concrete))
        return results

    # -- minimax search ----------------------------------------------------

    def _search(self, scalars, regions, patterns):
        survivors = self._survivors(scalars, patterns)
        if len(survivors) <= 1:
            return 0, None
        memo_key = (scalars, regions, patterns)
        if memo_key in self._memo:
            return self._memo[memo_key]
        blocks = self._candidate_blocks(scalars, regions)
        if not blocks:
            self._memo[memo_key] = (0, None)
            return 0, None
        best_cost, best_block = None, None
        for block in blocks:
            continuation = self._block_worst(
                block, scalars, regions, patterns)
            cost = block.fee + continuation
            if best_cost is None or cost < best_cost:
                best_cost, best_block = cost, block
        self._memo[memo_key] = (best_cost, best_block)
        return best_cost, best_block

    def _block_worst(self, block, scalars, regions, patterns):
        block_keys = self._block_keys(block)
        scalar_names = tuple(sorted(
            name for name, field in self.format.fields.items()
            if not field.is_array))
        pinned_scalars = dict(scalars)
        fresh_scalars = [name for name in scalar_names
                         if name in block_keys and name not in pinned_scalars]
        new_regions = self._block_regions(block) - regions
        worst = 0
        for values in itertools.product(
                *[self.format.fields[name].allowed
                  for name in fresh_scalars]):
            next_scalars = tuple(sorted({
                **pinned_scalars, **dict(zip(fresh_scalars, values))}.items()))
            for next_patterns in self._pattern_set_outcomes(
                    patterns, new_regions):
                cost, _ = self._search(
                    next_scalars, regions | new_regions, next_patterns)
                worst = max(worst, cost)
        return worst

    def _pattern_set_outcomes(self, patterns, new_regions):
        """
        Distinct canonical-pattern sets a region readout can produce.

        Each current pattern is shared by at least one channel; revealing
        a new region lets those channels split into any nonempty subset of
        the pattern's extensions. Only distinct patterns are tracked, since
        a variant survives only by holding on every distinct one, so the
        result is independent of the channel count.
        """
        if not new_regions:
            return {patterns}
        if not patterns:
            fresh = self._extend_pattern((), new_regions)
            return {frozenset(combo)
                    for size in range(1, len(fresh) + 1)
                    for combo in itertools.combinations(tuple(fresh), size)}
        choices_per_pattern = [
            self._nonempty_subsets(self._extend_pattern(pattern, new_regions))
            for pattern in patterns]
        outcomes = set()
        for chosen in itertools.product(*choices_per_pattern):
            merged = frozenset().union(*chosen)
            outcomes.add(merged)
        return outcomes

    def _nonempty_subsets(self, values):
        values = tuple(values)
        return [frozenset(combo)
                for size in range(1, len(values) + 1)
                for combo in itertools.combinations(values, size)]

    def _survivors(self, scalars, patterns):
        scalar_map = dict(scalars)
        survivors = set(self.format.variants)
        for pattern in patterns:
            region_bits = self._pattern_bits(pattern)
            representative = {
                region + "[0]": bit for region, bit in region_bits.items()}
            feasible_here = set()
            for name, variant in self.format.variants.items():
                for header in self._header_options(scalar_map):
                    context = self._guard_context(header)
                    if self._channel_feasible(variant, 0, header,
                                              context, representative):
                        feasible_here.add(name)
                        break
            survivors &= feasible_here
        return frozenset(survivors)

    # -- block helpers -----------------------------------------------------

    def _candidate_blocks(self, scalars, regions):
        revealed_regions = set(regions)
        revealed_scalars = {name for name, _ in scalars}
        blocks = []
        for block in self.storage.blocks:
            if not block.available:
                continue
            keys = self._block_keys(block)
            if all(self._key_name(key) in revealed_scalars
                   or (self.format.fields[
                       self.format.split_path(key)[0]].is_array
                       and self.format.split_path(key)[0] in revealed_regions)
                   for key in keys):
                continue
            blocks.append(block)
        return blocks

    def _key_name(self, key):
        return self.format.split_path(key)[0]

    def _block_regions(self, block):
        names = set()
        for offset in range(block.start, block.end):
            key = self.format.key_at(offset)
            if key is None:
                continue
            head, _ = self.format.split_path(key)
            if self.format.fields[head].is_array:
                names.add(head)
        return frozenset(names)

    def _block_keys(self, block):
        return frozenset(
            key for offset in range(block.start, block.end)
            for key in (self.format.key_at(offset),) if key is not None)

    def _collect_keys(self, path, sink):
        head, index = self.format.split_path(path)
        field = self.format.fields[head]
        if field.is_array and index is None:
            sink.update(field.element_name(i)
                        for i in range(len(field.offsets)))
        else:
            sink.add(field.element_name(index) if field.is_array
                     else field.name)

    # -- small enumeration primitives --------------------------------------

    def _header_options(self, pinned):
        scalars = [field for field in self.format.fields.values()
                   if not field.is_array]
        free = [field for field in scalars if field.name not in pinned]
        for values in itertools.product(
                *[field.allowed for field in free]):
            header = {field.name: pinned[field.name]
                      for field in scalars if field.name in pinned}
            header.update((field.name, value)
                          for field, value in zip(free, values))
            yield header

    def _channel_assignments(self, channel):
        arrays = [field for field in self.format.fields.values()
                  if field.is_array]
        keys = [field.element_name(channel) for field in arrays]
        for values in itertools.product(*[field.allowed for field in arrays]):
            yield dict(zip(keys, values))

    def _relation_holds(self, relation, channel, assignment, header):
        left = self._operand(relation.left, channel, assignment, header)
        right = self._operand(relation.right, channel, assignment, header)
        return left == right if relation.op == "==" else left != right

    def _operand(self, path, channel, assignment, header):
        head, index = self.format.split_path(path)
        field = self.format.fields[head]
        if field.is_array:
            key = field.element_name(index if index is not None else channel)
            return assignment[key]
        return header[head]

    def _guard_context(self, header):
        context = Container(header)
        for field in self.format.fields.values():
            if field.is_array:
                context[field.name] = [None] * len(field.offsets)
        return context
