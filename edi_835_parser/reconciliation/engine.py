from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from edi_835_parser.reconciliation.model import (
	BadTerminator,
	ByteRange,
	ClpEntry,
	ConfirmedSpan,
	ConstraintConflict,
	DisputedSpan,
	GroupResult,
	PendingOutcome,
	PendingTransaction,
	Receipt,
	Reconciliation,
)
from edi_835_parser.reconciliation.normalise import (
	allowed_readings,
	normalise_confirmations,
	normalise_disputes,
	read_archive,
)
from edi_835_parser.reconciliation.tokenizer import Token, tokenize


# A state is (number of ST segments seen, open transaction).  An open
# transaction is (ST02 control number, number of segments seen so far).
State = Tuple[int, Optional[Tuple[str, int]]]
_IDENTIFIERS_OUTSIDE_TRANSACTION = {'GS', 'GE', 'IEA', 'ISA'}


@dataclass
class _Variant:
	tokens: Tuple[Token, ...]
	interior: Tuple[Token, ...]
	assignment: Tuple[Tuple[int, int], ...]
	starts: Tuple[int, ...]

	@property
	def st_count(self) -> int:
		return len(self.starts)


@dataclass
class _Zone:
	start: int
	end: int
	disputes: Tuple[int, ...]
	variants: List[_Variant] = field(default_factory=list)


@dataclass
class _GroupContext:
	group_control: Optional[str]
	ge_target: Optional[int]
	ge_start: int
	start: int
	end: int
	has_disputes: bool
	disputes: Tuple[DisputedSpan, ...]
	zones: List[_Zone] = field(default_factory=list)


@dataclass
class _Outcome:
	kind: str
	receipt: Optional[Receipt] = None
	bad: Optional[Dict[str, Any]] = None
	assignments: List[Dict[int, int]] = field(default_factory=list)

	def signature(self):
		if self.kind == 'receipt':
			return ('receipt', self.receipt.signature())
		if self.kind == 'bad':
			return (
				'bad',
				self.bad.get('se_start'),
				self.bad.get('se_raw'),
				self.bad.get('se_control'),
				self.bad.get('expected_control'),
				self.bad.get('segment_count'),
				self.bad.get('se01'),
				self.bad.get('bpr02'),
				self.bad.get('transaction_range'),
			)
		return ('absent',)


@dataclass
class _PendingResult:
	kind: str
	pending: PendingTransaction


def reconcile(
		source,
		disputes=None,
		confirmations=None,
		previous: Optional[Reconciliation] = None,
) -> Reconciliation:
	"""Reconcile an 835 archive that has two readings for some byte spans.

	``source`` may be a path, raw bytes, or EDI text.  ``disputes`` accepts
	:class:`DisputedSpan` objects, dictionaries, or ``(start, end, a, b)``
	tuples.  Disputes may be listed in any order but must not overlap.

	``confirmations`` accepts :class:`ConfirmedSpan` objects or
	``(start, end, reading)`` / ``(start, reading)`` tuples.  A confirmation
	narrows the readings of every span it overlaps.

	The original ``parse(path).to_dataframe()`` behaviour is unchanged; this
	function is the separate reconciliation entry point.
	"""
	data, path = read_archive(source)

	normalised_disputes = normalise_disputes(disputes)
	if previous is not None:
		if not normalised_disputes:
			normalised_disputes = tuple(previous.disputes)
		combined = list(previous.confirmations)
		combined.extend(normalise_confirmations(confirmations))
		normalised_confirmations = _dedupe_confirmations(combined)
	else:
		normalised_confirmations = _dedupe_confirmations(normalise_confirmations(confirmations))

	for dispute in normalised_disputes:
		if dispute.end > len(data):
			raise ValueError(
				f'disputed span {(dispute.start, dispute.end)} extends beyond the '
				f'{len(data)}-byte archive'
			)

	readings = {
		index: allowed_readings(dispute, normalised_confirmations)
		for index, dispute in enumerate(normalised_disputes)
	}

	contexts = _build_groups(data, normalised_disputes, readings)

	groups = [_solve_group(context) for context in contexts]

	return Reconciliation(
		path=path,
		disputes=list(normalised_disputes),
		confirmations=normalised_confirmations,
		groups=groups,
		_archive=data,
	)


def _dedupe_confirmations(confirmations) -> Tuple[ConfirmedSpan, ...]:
	seen = set()
	result = []
	for confirmation in confirmations:
		key = (confirmation.start, confirmation.end, confirmation.reading)
		if key not in seen:
			seen.add(key)
			result.append(confirmation)

	result.sort(key=lambda item: item.start)
	return tuple(result)


def _fixed_tildes(data: bytes, disputes: Sequence[DisputedSpan]) -> List[int]:
	positions = []
	dispute_index = 0
	for position, value in enumerate(data):
		if value != 0x7E:  # '~'
			continue

		while dispute_index < len(disputes) and disputes[dispute_index].end <= position:
			dispute_index += 1

		inside = (
			dispute_index < len(disputes)
			and disputes[dispute_index].start <= position < disputes[dispute_index].end
		)
		if not inside:
			positions.append(position)

	return positions


def _build_groups(
		data: bytes,
		disputes: Sequence[DisputedSpan],
		readings: Dict[int, Tuple[int, ...]],
) -> List[_GroupContext]:
	segments = _fixed_segments(data, disputes)
	groups: List[_GroupContext] = []
	index = 0
	while index < len(segments):
		identifier, gs_token = segments[index]
		if identifier != 'GS':
			index += 1
			continue

		ge_index = next(
			(cursor for cursor in range(index + 1, len(segments)) if segments[cursor][0] == 'GE'),
			None,
		)
		if ge_index is None:
			break

		ge_token = segments[ge_index][1]
		group_start = gs_token.start
		group_end = ge_token.end
		inside = [
			dispute_index
			for dispute_index, dispute in enumerate(disputes)
			if dispute.start < group_end and group_start < dispute.end
		]

		context = _GroupContext(
			group_control=gs_token.element(6),
			ge_target=_to_int(ge_token.element(1)),
			ge_start=ge_token.start,
			start=group_start,
			end=group_end,
			has_disputes=bool(inside),
			disputes=disputes,
		)
		context.zones = _build_zones(data, context, readings, inside)
		groups.append(context)
		index = ge_index + 1

	return groups


def _fixed_segments(data: bytes, disputes: Sequence[DisputedSpan]) -> List[Tuple[str, Token]]:
	"""Segments delimited only by tildes that lie outside disputed spans.

	GS and GE are guaranteed to be in verified bytes, so this is enough to
	identify functional groups even when a dispute cuts inside a segment.
	"""
	segments: List[Tuple[str, Token]] = []
	cursor = 0
	dispute_index = 0

	while cursor < len(data):
		while cursor < len(data) and data[cursor] in (13, 10):
			cursor += 1
		if cursor >= len(data):
			break

		start = cursor
		while dispute_index < len(disputes) and disputes[dispute_index].end <= start:
			dispute_index += 1

		if dispute_index < len(disputes) and disputes[dispute_index].start <= start < disputes[dispute_index].end:
			# The segment begins inside a disputed span.  The disputed bytes
			# carry their own '~' characters; skip the whole span so the next
			# candidate starts after it.
			cursor = disputes[dispute_index].end
			while cursor < len(data) and data[cursor] in (13, 10):
				cursor += 1
			continue

		terminator = data.find(b'~', start)
		if terminator < 0:
			break

		# A disputed span may sit inside this segment; the segment boundary is
		# still the next fixed tilde after the span.
		while dispute_index < len(disputes) and disputes[dispute_index].start < terminator:
			if disputes[dispute_index].end > terminator:
				terminator = data.find(b'~', disputes[dispute_index].end)
				if terminator < 0:
					return segments
			dispute_index += 1

		raw = data[start:terminator + 1]
		body = raw[:-1]
		elements = tuple(
			element.decode('ascii', errors='replace').replace('\r', '').replace('\n', '')
			for element in body.split(b'*')
		)
		identifier = elements[0]
		segments.append((identifier, Token(
			identifier=identifier,
			raw=raw,
			start=start,
			end=terminator + 1,
			elements=elements,
		)))
		cursor = terminator + 1

	return segments


def _build_zones(
		data: bytes,
		context: _GroupContext,
		readings: Dict[int, Tuple[int, ...]],
		dispute_indices: Sequence[int],
) -> List[_Zone]:
	fixed = set()
	for position in _fixed_tildes(data, context.disputes):
		cut = position + 1
		if context.start < cut < context.end:
			fixed.add(cut)

	cuts = sorted({context.start, context.end, *fixed})
	zones = []
	for start, end in zip(cuts, cuts[1:]):
		zone_disputes = tuple(
			index
			for index in dispute_indices
			if context.disputes[index].start < end and start < context.disputes[index].end
		)

		for index in zone_disputes:
			dispute = context.disputes[index]
			if dispute.start < start or dispute.end > end:
				raise ValueError(
					f'disputed span {(dispute.start, dispute.end)} crosses a '
					f'verified segment boundary at {(start, end)}'
				)

		zone = _Zone(start, end, zone_disputes)
		zone.variants = _zone_variants(data, context, readings, zone)
		zones.append(zone)

	return zones


def _zone_variants(
		data: bytes,
		context: _GroupContext,
		readings: Dict[int, Tuple[int, ...]],
		zone: _Zone,
) -> List[_Variant]:
	if not zone.disputes:
		return [_make_variant(data[zone.start:zone.end], zone, (), context)]

	choices = [readings[index] for index in zone.disputes]
	if any(len(choice) == 0 for choice in choices):
		return []

	variants: Dict[Tuple[Any, ...], _Variant] = {}
	for selection in _product(choices):
		chunk = bytearray(data[zone.start:zone.end])
		assignment = []
		for dispute_index, reading_index in zip(zone.disputes, selection):
			dispute = context.disputes[dispute_index]
			local_start = dispute.start - zone.start
			local_end = dispute.end - zone.start
			chunk[local_start:local_end] = dispute.readings[reading_index]
			assignment.append((dispute_index, reading_index))

		variant = _make_variant(bytes(chunk), zone, tuple(assignment), context)
		variants.setdefault(_token_key(variant), variant)

	return list(variants.values())


def _token_key(variant: _Variant):
	return tuple((token.identifier, token.start, token.end, token.raw) for token in variant.interior)


def _make_variant(
		chunk: bytes,
		zone: _Zone,
		assignment: Tuple[Tuple[int, int], ...],
		context: _GroupContext,
) -> _Variant:
	disputed = bool(zone.disputes)
	tokens = tuple(
		token.as_disputed() if disputed else token
		for token in tokenize(chunk, offset=zone.start)
	)
	interior = tuple(
		token for token in tokens
		if not (
			(token.identifier == 'GS' and token.start == context.start)
			or (token.identifier == 'GE' and token.start == context.ge_start)
		)
	)
	starts = tuple(token.start for token in interior if token.identifier == 'ST')
	return _Variant(tokens=tokens, interior=interior, assignment=assignment, starts=starts)


def _product(choices: Sequence[Sequence[int]]):
	result = [()]
	for choice in choices:
		result = [prefix + (value,) for prefix in result for value in choice]
	return result


def _solve_group(context: _GroupContext) -> GroupResult:
	result = GroupResult(
		control_number=context.group_control,
		byte_range=(context.start, context.end),
		has_disputes=context.has_disputes,
	)

	if context.ge_target is None:
		result.constraints.append(ConstraintConflict(
			code='ge_count',
			message='GE01 is missing or not an integer; no group spelling can be accepted.',
			spans=_group_spans(context),
		))
		return result

	if any(not zone.variants for zone in context.zones):
		result.constraints.append(ConstraintConflict(
			code='confirmed_reading',
			message='A confirmation excludes every reading of at least one disputed span.',
			spans=tuple(
				ByteRange(zone.start, zone.end)
				for zone in context.zones
				if not zone.variants
			),
		))
		return result

	if context.has_disputes:
		return _solve_disputed(context, result)

	return _solve_verified(context, result)


def _solve_disputed(context: _GroupContext, result: GroupResult) -> GroupResult:
	model = _DisputedModel(context)

	if not model.has_legal_spelling():
		result.constraints.extend(model.conflicts())
		return result

	candidates = sorted({
		start
		for zone in context.zones
		for variant in zone.variants
		for start in variant.starts
	})

	for start in candidates:
		outcome = model.analyse(start)
		if outcome is None:
			continue
		if outcome.kind == 'receipt':
			result.receipts.append(outcome.receipt)
		elif outcome.kind == 'bad':
			result.bad_terminators.append(_bad_terminator_from(outcome.bad))
		elif outcome.kind == 'pending':
			result.pending.append(outcome.pending)

	result.receipts.sort(key=lambda receipt: receipt.st_start)
	result.pending.sort(key=lambda item: item.st_start if item.st_start is not None else -1)
	result.bad_terminators.sort(key=lambda item: item.st_start)
	return result


class _DisputedModel:

	def __init__(self, context: _GroupContext):
		self.context = context
		self.target = context.ge_target
		self.prefix: List[Set[State]] = [{(0, None)}]
		self._completion_cache: Dict[Tuple[int, State], bool] = {}

		# Reachable states after each zone.  This is a compact summary of
		# every GS-to-GE spelling; it never enumerates full-group products.
		for zone in context.zones:
			reachable: Set[State] = set()
			for variant in zone.variants:
				for state in self.prefix[-1]:
					final = _advance(state, variant.interior)
					if final is not None and final[0] <= self.target:
						reachable.add(final)
			self.prefix.append(reachable)

	@property
	def final_state(self) -> State:
		return self.target, None

	def has_legal_spelling(self) -> bool:
		return self.final_state in self.prefix[-1]

	def conflicts(self) -> List[ConstraintConflict]:
		counts = {state[0] for state in self.prefix[-1]}
		spans = _group_spans(self.context)

		if self.target not in counts:
			return [ConstraintConflict(
				code='ge_count',
				message=(
					f'GE01 says {self.target} transaction(s), but the original '
					f'segments allow only {sorted(counts)} transaction count(s).'
				),
				expected=self.target,
				actual=sorted(counts),
				spans=spans,
			)]

		open_controls = sorted({
			state[1][0]
			for state in self.prefix[-1]
			if state[0] == self.target and state[1] is not None
		})
		return [ConstraintConflict(
			code='no_legal_spelling',
			message=(
				'No GS-to-GE spelling satisfies every ST/SE control number, '
				'every SE segment count, and GE01 together.'
				+ (
					f' Transactions still open at GE belong to ST control(s) '
					f'{open_controls}.'
					if open_controls else ''
				)
			),
			spans=spans,
			expected=self.target,
			actual=sorted(counts),
		)]

	def analyse(self, start: int):
		first_zone = self._zone_index(start)
		if first_zone is None:
			return None

		outcomes: List[_Outcome] = []

		has_anchor = False
		for anchor in self.context.zones[first_zone].variants:
			index = _token_index(anchor.interior, start)
			if index is not None and anchor.interior[index].identifier == 'ST':
				has_anchor = True
				break

		if not has_anchor:
			# The ST start does not exist in any reading, so there is no
			# candidate transaction at this offset.
			return None

		for anchor in self.context.zones[first_zone].variants:
			index = _token_index(anchor.interior, start)
			if index is None or anchor.interior[index].identifier != 'ST':
				# This reading puts other bytes at the candidate offset.  It
				# is an 'absent' alternative only when it completes the group
				# without an ST at this offset.
				if self._absence_is_valid(first_zone, anchor):
					outcomes.append(_Outcome(
						kind='absent',
						assignments=[dict(anchor.assignment)],
					))
				continue

			pre_states = self._states_before(first_zone, anchor, index)
			if not pre_states:
				continue

			for pre_state in pre_states:
				state = _advance(pre_state, anchor.interior[index:index + 1])
				self._walk(
					start=start,
					zone_index=first_zone,
					anchor=anchor,
					token_index=index + 1,
					state=state,
					collected=[anchor.interior[index]],
					assignments=dict(anchor.assignment),
					outcomes=outcomes,
				)

		if not outcomes:
			return None

		distinct: Dict[Any, _Outcome] = {}
		for outcome in outcomes:
			signature = outcome.signature()
			distinct.setdefault(signature, outcome)

		if len(distinct) == 1:
			return distinct[next(iter(distinct))]

		receipts = [item for item in distinct.values() if item.kind == 'receipt']
		if len(receipts) == 1 and not any(item.kind == 'absent' for item in distinct.values()):
			receipt = receipts[0]
			if any(item.kind == 'bad' for item in distinct.values()):
				# Two readings disagree only about how this transaction ends.
				# Without a confirmed ending, the amount cannot be posted.
				receipt = None

			if receipt is not None:
				return receipt

		return _PendingResult(
			kind='pending',
			pending=_build_pending(start, outcomes, self.context),
		)

	def _walk(
			self,
			start: int,
			zone_index: int,
			anchor: _Variant,
			token_index: int,
			state: Optional[State],
			collected: List[Token],
			assignments: Dict[int, int],
			outcomes: List[_Outcome],
	) -> None:
		"""Walk from the anchored ST, pinning only the anchor's zone.

		Later zones are explored freely; the anchor zone is pinned to the
		reading that supplied the candidate ST.
		"""
		first_zone = self._zone_index(start)
		if zone_index == first_zone:
			self._walk_tokens(
				start, zone_index, anchor, anchor.interior, token_index,
				state, collected, assignments, outcomes,
			)
			return

		for following in self.context.zones[zone_index].variants:
			merged = dict(assignments)
			merged.update(dict(following.assignment))
			self._walk_tokens(
				start, zone_index, following, following.interior, 0,
				state, collected, merged, outcomes,
			)

	def _walk_tokens(
			self,
			start: int,
			zone_index: int,
			variant: _Variant,
			tokens: Tuple[Token, ...],
			token_index: int,
			state: Optional[State],
			collected: List[Token],
			assignments: Dict[int, int],
			outcomes: List[_Outcome],
	) -> None:
		collected = list(collected)

		for index in range(token_index, len(tokens)):
			token = tokens[index]

			if token.identifier == 'ST':
				return

			if token.identifier == 'SE':
				closing = _advance(state, [token])
				if closing is None:
					return

				transactions = collected + [token]
				segment_count = len(transactions)
				control_ok = token.element(2) == collected[0].element(2)
				count_ok = _to_int(token.element(1)) == segment_count

				if control_ok and count_ok:
					receipt = _build_receipt(self.context, transactions)
					if receipt is None:
						return
					if self._can_finish_after(zone_index, variant, index + 1, closing):
						outcomes.append(_Outcome(
							kind='receipt',
							receipt=receipt,
							assignments=[dict(assignments)],
						))
					return

				if self._can_finish_after(zone_index, variant, index + 1, closing):
					outcomes.append(_Outcome(
						kind='bad',
						bad=_bad_terminator_dict(transactions, token, None),
						assignments=[dict(assignments)],
					))
				return

			if token.identifier in _IDENTIFIERS_OUTSIDE_TRANSACTION:
				return

			state = _advance(state, [token])
			if state is None or state[0] > self.target:
				return
			collected.append(token)

		if zone_index + 1 >= len(self.context.zones):
			return

		for following in self.context.zones[zone_index + 1].variants:
			merged = dict(assignments)
			merged.update(dict(following.assignment))
			self._walk_tokens(
				start, zone_index + 1, following, following.interior, 0,
				state, collected, merged, outcomes,
			)

	def _absence_is_valid(self, zone_index: int, variant: _Variant) -> bool:
		# Called only for a variant that does not contain the candidate ST.
		# It is a genuine 'absent' branch when the variant still completes a
		# legal GS-to-GE spelling.
		for state in self.prefix[zone_index]:
			final = _advance(state, variant.interior)
			if final is not None and final[0] <= self.target and self._can_finish(zone_index + 1, final):
				return True
		return False

	def _states_before(self, zone_index: int, variant: _Variant, token_index: int) -> Set[State]:
		states: Set[State] = set()
		prefix_tokens = variant.interior[:token_index]
		for state in self.prefix[zone_index]:
			final = _advance(state, prefix_tokens)
			if final is not None:
				states.add(final)
		return states

	def _can_finish_after(self, zone_index: int, variant: _Variant, token_index: int, state: State) -> bool:
		rest = _advance(state, variant.interior[token_index:])
		if rest is None:
			return False
		return self._can_finish(zone_index + 1, rest)

	def _can_finish(self, zone_index: int, state: Optional[State]) -> bool:
		if state is None:
			return False
		if zone_index >= len(self.context.zones):
			return state == self.final_state

		key = (zone_index, state)
		if key in self._completion_cache:
			return self._completion_cache[key]

		# Mark in progress to avoid exponential re-entry; the zone graph is
		# acyclic, so a state cannot legitimately cycle back to itself.
		self._completion_cache[key] = False
		result = False
		for variant in self.context.zones[zone_index].variants:
			final = _advance(state, variant.interior)
			if final is not None and final[0] <= self.target and self._can_finish(zone_index + 1, final):
				result = True
				break

		self._completion_cache[key] = result
		return result

	def _zone_index(self, offset: int) -> Optional[int]:
		for index, zone in enumerate(self.context.zones):
			if zone.start <= offset < zone.end:
				return index
		return None


def _build_pending(start: int, outcomes: Sequence[_Outcome], context: _GroupContext) -> PendingTransaction:
	distinct: Dict[Any, _Outcome] = {}
	for outcome in outcomes:
		distinct.setdefault(outcome.signature(), outcome)

	differing_fields = _differing_fields(distinct)
	pending_outcomes = []
	for outcome in distinct.values():
		if outcome.kind == 'receipt':
			receipt = outcome.receipt
			pending_outcomes.append(PendingOutcome(
				present=True,
				receipt=receipt,
				summary=(
					f'ST {receipt.st_control} would post {receipt.bpr02} with '
					f'CLP {", ".join(str(value) for value in receipt.clp01s) or "(none)"} '
					f'over bytes {receipt.transaction_range[0]}-{receipt.transaction_range[1]}'
				),
				differing_fields=differing_fields,
			))
		elif outcome.kind == 'bad':
			bad = _bad_terminator_from(outcome.bad)
			pending_outcomes.append(PendingOutcome(
				present=True,
				receipt=None,
				summary=(
					f'ST {bad.st_control} would be withheld: {bad.reason} '
					f'({bad.se_raw or "no SE"} at byte {bad.se_start})'
				),
				differing_fields=differing_fields + ('terminator',),
				bad_terminator=bad,
			))
		else:
			pending_outcomes.append(PendingOutcome(
				present=False,
				summary='transaction would be absent from this spelling',
				differing_fields=differing_fields,
			))

	controls = tuple(sorted({
		outcome.receipt.st_control
		for outcome in distinct.values()
		if outcome.kind == 'receipt'
	}))

	spans = tuple(
		context.disputes[index].range
		for index in _differing_spans(outcomes)
	)

	return PendingTransaction(
		st_start=start,
		candidate_starts=(start,),
		st_controls=controls,
		disputed_spans=spans,
		outcomes=tuple(pending_outcomes),
		reason='transaction is not identical in every legal GS-to-GE spelling',
	)


def _differing_spans(outcomes: Sequence[_Outcome]) -> List[int]:
	assignments = [assignment for outcome in outcomes for assignment in outcome.assignments]
	indices = sorted({index for assignment in assignments for index in assignment})
	differing = []
	for index in indices:
		values = {assignment.get(index) for assignment in assignments}
		if len(values) > 1 or None in values:
			differing.append(index)
	return differing


def _differing_fields(distinct: Dict[Any, _Outcome]) -> Tuple[str, ...]:
	if len(distinct) <= 1:
		return ()

	fields: Set[str] = set()
	receipts = [item.receipt for item in distinct.values() if item.kind == 'receipt']
	if any(item.kind == 'absent' for item in distinct.values()):
		fields.add('presence')

	if len(receipts) > 1:
		first = receipts[0]
		for receipt in receipts[1:]:
			for field_name, left, right in (
				('st_range', receipt.st_range, first.st_range),
				('se_range', receipt.se_range, first.se_range),
				('payer', receipt.payer, first.payer),
				('bpr02', receipt.bpr02, first.bpr02),
				('clp01', receipt.clp01s, first.clp01s),
				('clp04', receipt.clp04s, first.clp04s),
				('segments', receipt.segments, first.segments),
			):
				if left != right:
					fields.add(field_name)

	return tuple(sorted(fields))


def _solve_verified(context: _GroupContext, result: GroupResult) -> GroupResult:
	tokens = [token for zone in context.zones for variant in zone.variants for token in variant.interior]
	tokens.sort(key=lambda token: token.start)

	target = context.ge_target
	st_tokens = [token for token in tokens if token.identifier == 'ST']
	if target != len(st_tokens):
		result.constraints.append(ConstraintConflict(
			code='ge_count',
			message=(
				f'GE01 says {target} transaction(s), but the physical segment '
				f'stream contains {len(st_tokens)} ST segment(s).'
			),
			expected=target,
			actual=len(st_tokens),
			spans=[],
		))

	index = 0
	while index < len(tokens):
		token = tokens[index]
		if token.identifier != 'ST':
			index += 1
			continue

		next_st = next(
			(cursor for cursor in range(index + 1, len(tokens)) if tokens[cursor].identifier == 'ST'),
			len(tokens),
		)
		se_token = next(
			(
				tokens[cursor]
				for cursor in range(index + 1, next_st)
				if tokens[cursor].identifier == 'SE'
			),
			None,
		)

		if se_token is None:
			stop = tokens[next_st].start if next_st < len(tokens) else context.ge_start
			result.bad_terminators.append(BadTerminator(
				st_start=token.start,
				st_control=token.element(2),
				transaction_range=(token.start, stop),
				se_start=None,
				se_end=None,
				se_raw=None,
				se_control=None,
				expected_control=token.element(2),
				segment_count=None,
				se01=None,
				bpr02=None,
				reason='SE missing before the next ST segment',
			))
			index = next_st
			continue

		collected = tokens[index:next_st]
		actual_count = len(
			[item for item in collected if item.start <= se_token.start]
		)
		control_ok = se_token.element(2) == token.element(2)
		count_ok = _to_int(se_token.element(1)) == actual_count

		if control_ok and count_ok:
			receipt = _build_receipt(context, collected)
			if receipt is not None:
				result.receipts.append(receipt)
		else:
			stop = tokens[next_st].start if next_st < len(tokens) else se_token.end
			result.bad_terminators.append(BadTerminator(
				st_start=token.start,
				st_control=token.element(2),
				transaction_range=(token.start, stop),
				se_start=se_token.start,
				se_end=se_token.end,
				se_raw=se_token.raw.decode('ascii', errors='replace'),
				se_control=se_token.element(2),
				expected_control=token.element(2),
				segment_count=actual_count,
				se01=_to_int(se_token.element(1)),
				bpr02=_bpr02(collected),
				reason='SE control number or segment count does not match ST',
			))

		index = next_st

	result.receipts.sort(key=lambda receipt: receipt.st_start)
	result.bad_terminators.sort(key=lambda item: item.st_start)
	return result


def _build_receipt(context: _GroupContext, tokens: Sequence[Token]) -> Optional[Receipt]:
	if not tokens:
		return None

	st = tokens[0]
	se = tokens[-1]
	if st.identifier != 'ST' or se.identifier != 'SE':
		return None

	bpr = next((token for token in tokens if token.identifier == 'BPR'), None)
	payer = next(
		(
			token for token in tokens
			if token.identifier == 'N1' and (token.element(1) or '').strip() == 'PR'
		),
		None,
	)

	clps = tuple(
		ClpEntry(
			clp01=token.element(1),
			clp04=token.element(4),
			segment=token.as_ref(),
		)
		for token in tokens
		if token.identifier == 'CLP'
	)

	return Receipt(
		group_control=context.group_control,
		st_start=st.start,
		st_control=st.element(2),
		st_range=(st.start, st.end),
		se_range=(se.start, se.end),
		payer=(payer.element(2) if payer is not None else None),
		payer_segment=payer.as_ref() if payer is not None else None,
		bpr02=(bpr.element(2) if bpr is not None else None),
		bpr_segment=bpr.as_ref() if bpr is not None else None,
		clps=clps,
		segments=tuple(token.as_ref() for token in tokens),
	)


def _bad_terminator_dict(
		tokens: Sequence[Token],
		se_token: Optional[Token],
		next_start: Optional[int],
	) -> Dict[str, Any]:
	st = tokens[0]
	se = se_token if se_token is not None else (tokens[-1] if tokens else None)
	has_se = se is not None and se.identifier == 'SE'
	stop = next_start if next_start is not None else (se.end if has_se else st.end)

	if next_start is None and has_se:
		closing_end = se.end
	elif has_se:
		closing_end = se.start
	else:
		closing_end = stop

	return {
		'st_start': st.start,
		'st_control': st.element(2),
		'transaction_range': (st.start, stop),
		'se_start': se.start if has_se else None,
		'se_end': se.end if has_se else None,
		'se_raw': se.raw.decode('ascii', errors='replace') if has_se else None,
		'se_control': se.element(2) if has_se else None,
		'expected_control': st.element(2),
		'segment_count': len([item for item in tokens if item.end <= closing_end]) if tokens else None,
		'se01': _to_int(se.element(1)) if has_se else None,
		'bpr02': _bpr02(tokens),
		'reason': (
			'SE control number or segment count does not match ST'
			if has_se else
			'SE missing before the next ST segment'
		),
	}


def _bad_terminator_from(bad: Dict[str, Any]) -> BadTerminator:
	return BadTerminator(
		st_start=bad.get('st_start'),
		st_control=bad.get('st_control'),
		transaction_range=bad.get('transaction_range'),
		se_start=bad.get('se_start'),
		se_end=bad.get('se_end'),
		se_raw=bad.get('se_raw'),
		se_control=bad.get('se_control'),
		expected_control=bad.get('expected_control'),
		segment_count=bad.get('segment_count'),
		se01=bad.get('se01'),
		bpr02=bad.get('bpr02'),
		reason=bad.get('reason', ''),
	)


def _bpr02(tokens: Sequence[Token]) -> Optional[str]:
	bpr = next((token for token in tokens if token.identifier == 'BPR'), None)
	return bpr.element(2) if bpr is not None else None


def _advance(state: Optional[State], tokens: Sequence[Token]) -> Optional[State]:
	if state is None:
		return None

	count, open_transaction = state
	for token in tokens:
		identifier = token.identifier

		if identifier in _IDENTIFIERS_OUTSIDE_TRANSACTION:
			return None

		if identifier == 'ST':
			if open_transaction is not None:
				return None
			open_transaction = (token.element(2), 1)
			count += 1
			continue

		if identifier == 'SE':
			if open_transaction is None:
				# An SE produced by disputed bytes only counts as a legal
				# spelling when it actually closes an ST.
				if token.disputed:
					return None
				return None

			if token.disputed:
				# In disputed bytes an SE is only a legal close when its
				# control number and segment count match the ST.  A reading
				# that fails those checks is not a legal GS-to-GE spelling.
				st_control, segment_count = open_transaction
				if token.element(2) != st_control:
					return None
				if _to_int(token.element(1)) != segment_count + 1:
					return None

			# Verified SE segments keep a structural close, so a physically
			# bad SE can be reported without poisoning the whole group.
			open_transaction = None
			continue

		if open_transaction is None:
			return None

		st_control, segment_count = open_transaction
		open_transaction = (st_control, segment_count + 1)

	return count, open_transaction


def _token_index(tokens: Sequence[Token], start: int) -> Optional[int]:
	for index, token in enumerate(tokens):
		if token.start == start:
			return index
	return None


def _group_spans(context: _GroupContext) -> Tuple[ByteRange, ...]:
	return tuple(
		dispute.range
		for dispute in context.disputes
		if dispute.start < context.end and context.start < dispute.end
	)


def _to_int(value) -> Optional[int]:
	if value is None:
		return None
	try:
		return int(value)
	except (TypeError, ValueError):
		return None
