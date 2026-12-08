"""Dual-reader packaging for EDI 835 service files.

Two acceptance readers are reconciled without changing either one:

source contract
	Every segment is split with the separators declared in the ISA header
	(element at byte 3, component at byte 104, terminator at byte 105).

legacy service
	Every segment is split with the historical guess in
	``segments.utilities.split_segment``: count ``*`` and ``|`` and pick the
	majority, then split an SVC composite on whichever of ``^ : > <`` occurs
	first-most.

A package is one ISA interchange, so each package may declare its own pair of
separators.  Occurrences that cannot share a contract are placed in separate
packages.  A plan is only emitted when every package reopens under both
readers and every claim keeps its parent, amounts, modifiers and references.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple, Union

from edi_835_parser import delimiters

ELEMENT_CANDIDATES = ('*', '|')
COMPONENT_CANDIDATES = ('^', ':', '>', '<')
COMPONENT_ORDER = {char: index for index, char in enumerate(COMPONENT_CANDIDATES)}
CONTROL_DIGITS = 9
TXN_SET_ID = '005010X221A1'
DEFAULT_SEGMENT_TERMINATOR = '~'


@dataclass(frozen=True)
class Allowance:
	"""Surplus empty fields and empty components allowed for one segment."""

	empty_fields: int = 0
	empty_components: int = 0


#: Compatibility policy used when the caller does not supply one.  The extra
#: empty component is only licensed on SVC; the extra empty field only on REF.
DEFAULT_ALLOWANCE: Dict[str, Allowance] = {
	'REF': Allowance(empty_fields=1),
	'SVC': Allowance(empty_components=1),
}


def normalise_allowance(policy) -> Dict[str, Allowance]:
	if policy is None:
		policy = DEFAULT_ALLOWANCE
	result = {}
	for identifier, value in policy.items():
		if isinstance(value, Allowance):
			result[identifier] = value
		elif isinstance(value, int):
			result[identifier] = Allowance(empty_components=value)
		elif isinstance(value, (tuple, list)):
			result[identifier] = Allowance(int(value[0]), int(value[1]))
		else:
			result[identifier] = Allowance(getattr(value, 'empty_fields', 0),
										   getattr(value, 'empty_components', 0))
	return result


def allowance_for(policy: Dict[str, Allowance], identifier: str) -> Allowance:
	return policy.get(identifier, Allowance())


# ---------------------------------------------------------------------------
# Canonical segments
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Token:
	parts: Tuple[str, ...]
	composite: bool = False

	def canonical(self):
		return ('C', self.parts) if self.composite else ('A', self.parts[0])


@dataclass(frozen=True)
class Segment:
	identifier: str
	tokens: Tuple[Token, ...]

	def canonical(self):
		return (self.identifier, tuple(token.canonical() for token in self.tokens))


@dataclass(frozen=True)
class DelimiterChoice:
	element: str
	component: str

	def __str__(self) -> str:
		return f"element={self.element!r} component={self.component!r}"


@dataclass(frozen=True)
class Extras:
	fields: int = 0
	components: int = 0

	def total(self) -> int:
		return self.fields + self.components


def sha256_hex(data: bytes) -> str:
	return hashlib.sha256(data).hexdigest()


def _terminated(text: str, terminator: str) -> List[str]:
	return [part.strip() for part in text.split(terminator) if part.strip()]


def segment_tokens(raw: str, element: str, component: str) -> Segment:
	values = raw.split(element)
	identifier = values[0]
	if identifier == 'SVC':
		# The legacy service reader treats SVC element 1 as the composite
		# identifier and only that value is split on the component separator.
		return Segment(identifier, tuple(
			Token(tuple(value.split(component)), True) if index == 0 else Token((value,), False)
			for index, value in enumerate(values[1:])))
	return Segment(identifier, tuple(Token((value,), False) for value in values[1:]))


def read_segments(text: str, element: str, component: str,
				  terminator: str = DEFAULT_SEGMENT_TERMINATOR) -> List[Segment]:
	return [segment_tokens(raw, element, component) for raw in _terminated(text, terminator)]


def read_legacy_segments(text: str) -> List[Segment]:
	"""Project bytes through the historical splitters and nothing else.

	The legacy SVC reader only splits its first element on a guessed
	component delimiter; every other value stays a literal.
	"""
	segments = []
	for raw in _terminated(text, DEFAULT_SEGMENT_TERMINATOR):
		values = delimiters.legacy_tokens(raw)
		identifier = values[0]
		tokens = []
		for index, value in enumerate(values[1:]):
			if identifier == 'SVC' and index == 0:
				component = delimiters.legacy_component_delimiter(value)
				tokens.append(Token(tuple(value.split(component)), True))
			else:
				tokens.append(Token((value,), False))
		segments.append(Segment(identifier, tuple(tokens)))
	return segments


def read_strict_segments(text: str) -> List[Segment]:
	d = delimiters.discover(text)
	return read_segments(text, d.element, d.component, d.terminator)


def strip_envelope(segments: Sequence[Segment]):
	start = next((i for i, s in enumerate(segments) if s.identifier == 'ST'), None)
	if start is None:
		raise ValueError('a 835 package must contain an ST segment')
	stop = next((i for i in range(start, len(segments)) if segments[i].identifier == 'SE'),
				len(segments))
	body = list(segments[start:stop])
	first_claim = next((i for i, s in enumerate(body) if s.identifier == 'CLP'), None)
	if first_claim is None:
		return tuple(body), []

	header = tuple(s for s in body[:first_claim] if s.identifier != 'LX')
	blocks: List[List[Segment]] = []
	current: Optional[List[Segment]] = None
	for segment in body[first_claim:]:
		if segment.identifier == 'LX':
			continue
		if segment.identifier == 'CLP':
			if current is not None:
				blocks.append(current)
			current = [segment]
		elif current is not None:
			current.append(segment)
	if current is not None:
		blocks.append(current)
	return header, [tuple(block) for block in blocks if block]


def claim_digest(block: Sequence[Segment]) -> str:
	payload = tuple(segment.canonical() for segment in block)
	return sha256_hex(repr(payload).encode('utf-8'))


def claim_icn(block: Sequence[Segment]) -> str:
	for segment in block:
		if segment.identifier == 'CLP':
			# CLP*marker*status*charge*paid*patient_resp*type*icn.  Tokens
			# exclude the identifier, so element 7 is token 6.
			return segment.tokens[6].parts[0] if len(segment.tokens) > 6 else ''
	return ''


@dataclass
class Occurrence:
	icn: str
	source: str
	segments: Tuple[Segment, ...]
	header: Tuple[Segment, ...]
	isa: Tuple[str, ...]
	digest: str

	@property
	def marker(self) -> str:
		for segment in self.segments:
			if segment.identifier == 'CLP' and len(segment.tokens) > 1:
				return segment.tokens[1].parts[0]
		return ''


@dataclass
class Volume:
	name: str
	occurrences: List[Occurrence] = field(default_factory=list)


def isa_fields(text: str) -> Tuple[str, ...]:
	d = delimiters.discover(text)
	if not text.startswith('ISA') or len(text) < 106:
		return ('ISA', '00', '', '00', '', 'ZZ', 'SENDER', 'ZZ', 'RECEIVER',
				'260101', '1200', '^', '00501', '000000001', '0', 'T', ':')
	return tuple(text[:106].split(d.element)[:17])


def read_volume(data: Union[str, bytes, bytearray], name: str = None,
				element: str = None, component: str = None) -> Volume:
	if isinstance(data, (bytes, bytearray)):
		text = delimiters.decode(bytes(data))
	elif isinstance(data, str) and os.path.exists(os.path.expanduser(data)):
		with open(os.path.expanduser(data), 'rb') as handle:
			text = delimiters.decode(handle.read())
		name = name or os.path.basename(data)
	else:
		text = delimiters.decode(data)

	if element is None or component is None:
		segments = read_strict_segments(text)
	else:
		segments = read_segments(text, element, component)
	header, blocks = strip_envelope(segments)
	fields = isa_fields(text)
	volume = Volume(name or 'volume')
	for block in blocks:
		volume.occurrences.append(Occurrence(
			icn=claim_icn(block),
			source=volume.name,
			segments=block,
			header=header,
			isa=fields,
			digest=claim_digest(block),
		))
	return volume


# ---------------------------------------------------------------------------
# Surplus calculations
# ---------------------------------------------------------------------------

def render_token(token: Token, component: str, extra_components: int = 0) -> str:
	if token.composite:
		return component.join(token.parts + (('',) * extra_components))
	return token.parts[0]


def is_empty(token: Token) -> bool:
	"""True only for a genuinely blank field; literal separators are content."""
	if token.composite:
		return all(part == '' for part in token.parts)
	return token.parts[0] == ''


def render_values(segment: Segment, component: str, extra_components: int = 0) -> List[str]:
	values = []
	for index, token in enumerate(segment.tokens):
		extra = extra_components if (segment.identifier == 'SVC' and index == 0) else 0
		values.append(render_token(token, component, extra))
	return values


def render_segment(segment: Segment, choice: DelimiterChoice, extras: Extras = Extras()) -> str:
	values = render_values(segment, choice.component, extras.components)
	body = choice.element.join(values)
	if extras.fields:
		body += choice.element * extras.fields
	return segment.identifier + choice.element + body if values else (segment.identifier + choice.element)


def _contains(token: Token, char: str) -> bool:
	if token.composite:
		return any(char in part for part in token.parts)
	return char in token.parts[0]


def literal_conflict(segment: Segment, choice: DelimiterChoice) -> Optional[str]:
	for token in segment.tokens:
		if _contains(token, choice.element):
			return f'value contains the element separator {choice.element!r}'
		if token.composite and any(choice.component in part for part in token.parts):
			return f'value contains the component separator {choice.component!r}'
	return None


def component_surplus(composite: str, chosen: str) -> int:
	"""Extra chosen components needed so the legacy guess selects ``chosen``."""
	counts = {char: composite.count(char) for char in COMPONENT_CANDIDATES}
	chosen_index = COMPONENT_ORDER[chosen]
	needed = 0
	for char in COMPONENT_CANDIDATES:
		if char == chosen:
			continue
		threshold = counts[char] + (1 if COMPONENT_ORDER[char] < chosen_index else 0)
		needed = max(needed, threshold - counts[chosen])
	return max(0, needed)


def field_surplus(body: str, chosen: str) -> int:
	"""Extra chosen elements needed so the legacy guess selects ``chosen``.

	The legacy reader compares ``len(segment.split('*'))`` with
	``len(segment.split('|'))`` and prefers ``*`` only on a strict win.  One
	occurrence of the chosen character is already supplied by the element
	separator before the body, hence the counts below.
	"""
	if chosen == '*':
		return max(0, body.count('|') - body.count('*'))
	return max(0, body.count('*') - body.count('|'))


def segment_extras(segment: Segment, choice: DelimiterChoice,
				   allowance: Allowance) -> Optional[Extras]:
	if literal_conflict(segment, choice):
		return None

	component_extra = 0
	if segment.identifier == 'SVC' and segment.tokens and segment.tokens[0].composite:
		component_extra = component_surplus(render_token(segment.tokens[0], choice.component),
											choice.component)
		if component_extra > allowance.empty_components:
			return None

	values = render_values(segment, choice.component, component_extra)
	body = choice.element.join(values)
	field_extra = field_surplus(body, choice.element)
	if field_extra > allowance.empty_fields:
		return None

	extras = Extras(field_extra, component_extra)
	rendered = render_segment(segment, choice, extras)
	if delimiters.legacy_tokens(rendered) != rendered.split(choice.element):
		return None
	if segment.identifier == 'SVC' and segment.tokens and segment.tokens[0].composite:
		composite = render_token(segment.tokens[0], choice.component, component_extra)
		if delimiters.legacy_component_delimiter(composite) != choice.component:
			return None
	return extras


def segment_requirements(segments: Sequence[Segment], choice: DelimiterChoice,
						 policy: Dict[str, Allowance]) -> Optional[List[Extras]]:
	requirements = []
	for segment in segments:
		extras = segment_extras(segment, choice, allowance_for(policy, segment.identifier))
		if extras is None:
			return None
		requirements.append(extras)
	return requirements


def occurrence_options(occurrence: Occurrence, policy) -> list:
	options = []
	for element in ELEMENT_CANDIDATES:
		for component in COMPONENT_CANDIDATES:
			choice = DelimiterChoice(element, component)
			header = segment_requirements(occurrence.header, choice, policy)
			if header is None:
				continue
			body = segment_requirements(occurrence.segments, choice, policy)
			if body is None:
				continue
			options.append((choice, header, body))
	return options


# ---------------------------------------------------------------------------
# Blocking diagnostics from a real legacy read
# ---------------------------------------------------------------------------

@dataclass
class Blocker:
	icn: str
	source: str
	identifier: str
	segment_text: str
	legacy_fields: Tuple[str, ...]
	reason: str

	def __str__(self) -> str:
		return (f'{self.source} ICN {self.icn}: {self.identifier} blocked by {self.reason}; '
				f'legacy read produced {list(self.legacy_fields)} from {self.segment_text!r}')


def legacy_projection(segment: Segment) -> Tuple[str, ...]:
	raw = render_segment(segment, DelimiterChoice('*', ':'))
	fields = tuple(delimiters.legacy_tokens(raw))
	if segment.identifier == 'SVC' and len(fields) > 1:
		value = fields[1]
		parts = tuple(value.split(delimiters.legacy_component_delimiter(value)))
		return fields[:1] + parts + fields[2:]
	return fields


def explain_blocker(occurrence: Occurrence, policy) -> Blocker:
	failures: Dict[str, int] = {}
	for element in ELEMENT_CANDIDATES:
		for component in COMPONENT_CANDIDATES:
			choice = DelimiterChoice(element, component)
			for segment in list(occurrence.header) + list(occurrence.segments):
				if segment_extras(segment, choice, allowance_for(policy, segment.identifier)) is None:
					failures[segment.identifier] = failures.get(segment.identifier, 0) + 1

	segments = list(occurrence.header) + list(occurrence.segments)
	if failures:
		identifier = max(failures, key=failures.get)
		segment = next(item for item in segments if item.identifier == identifier)
	else:
		segment = occurrence.segments[0]

	raw = render_segment(segment, DelimiterChoice('*', ':'))
	reason = 'neither reader can agree on this segment within the allowance'
	conflict = literal_conflict(segment, DelimiterChoice('*', ':'))
	if conflict:
		reason = conflict
	return Blocker(
		icn=occurrence.icn,
		source=occurrence.source,
		identifier=segment.identifier,
		segment_text=raw,
		legacy_fields=legacy_projection(segment),
		reason=reason,
	)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

@dataclass
class PackagePlan:
	choice: DelimiterChoice
	occurrences: List[Occurrence]
	header: Tuple[Segment, ...]
	header_extras: List[Extras]
	body_extras: List[List[Extras]]

	@property
	def surplus_fields(self) -> int:
		return (sum(item.fields for item in self.header_extras)
				+ sum(item.fields for body in self.body_extras for item in body))

	@property
	def surplus_components(self) -> int:
		return (sum(item.components for item in self.header_extras)
				+ sum(item.components for body in self.body_extras for item in body))


@dataclass
class PlanResult:
	packages: List[PackagePlan] = field(default_factory=list)
	blockers: List[Blocker] = field(default_factory=list)
	duplicates: List[dict] = field(default_factory=list)
	already_signed: List[dict] = field(default_factory=list)
	complete: bool = True

	@property
	def package_count(self) -> int:
		return len(self.packages)

	@property
	def occurrences(self) -> List[Occurrence]:
		return [item for package in self.packages for item in package.occurrences]

	@property
	def surplus_components(self) -> int:
		return sum(package.surplus_components for package in self.packages)

	@property
	def surplus_fields(self) -> int:
		return sum(package.surplus_fields for package in self.packages)


def header_identity(header: Sequence[Segment]) -> str:
	"""Envelope identity excluding package-level totals and control numbers."""
	tokens = []
	for segment in header:
		items = [list(token.parts) for token in segment.tokens]
		if segment.identifier == 'ST' and len(items) > 1:
			items[1] = ['<control>']
		if segment.identifier == 'BPR' and len(items) > 2:
			items[2] = ['<amount>']
		if segment.identifier == 'GS' and len(items) > 5:
			items[5] = ['<control>']
		tokens.append((segment.identifier, tuple(tuple(item) for item in items)))
	return sha256_hex(repr(tuple(tokens)).encode('utf-8'))


def plan_packages(volumes: Sequence[Volume], signed: 'SignatureLedger' = None,
				  allowance=None) -> PlanResult:
	"""Plan the fewest dual-readable packages for unsigned occurrences."""
	policy = normalise_allowance(allowance)
	result = PlanResult()

	groups: Dict[str, List[Tuple[Occurrence, list]]] = {}
	seen_icn: Dict[str, Occurrence] = {}
	seen_digest: Dict[str, Occurrence] = {}

	for volume in volumes:
		for occurrence in volume.occurrences:
			if signed is not None:
				conflict = signed.conflict_for(occurrence)
				if conflict is not None:
					result.complete = False
					result.blockers.append(_signature_conflict(occurrence, conflict))
					continue
				if signed.matches(occurrence):
					result.already_signed.append({
						'icn': occurrence.icn,
						'source': occurrence.source,
						'signature': signed.find(occurrence.icn).key,
					})
					continue

			if occurrence.icn in seen_icn:
				first = seen_icn[occurrence.icn]
				if first.digest != occurrence.digest:
					result.complete = False
					result.blockers.append(_duplicate_conflict(occurrence, first))
				else:
					result.duplicates.append({'icn': occurrence.icn,
											  'source': occurrence.source,
											  'first': first.source})
				continue
			seen_icn[occurrence.icn] = occurrence

			if occurrence.digest in seen_digest:
				result.duplicates.append({'icn': occurrence.icn,
										  'source': occurrence.source,
										  'first': seen_digest[occurrence.digest].source})
				continue
			seen_digest[occurrence.digest] = occurrence

			options = occurrence_options(occurrence, policy)
			if not options:
				result.complete = False
				result.blockers.append(explain_blocker(occurrence, policy))
				continue
			groups.setdefault(header_identity(occurrence.header), []).append((occurrence, options))

	for records in groups.values():
		result.packages.extend(_cover_group(records))

	result.packages.sort(key=lambda package: (len(package.occurrences), str(package.choice)))
	return result


def _cover_group(records: Sequence[Tuple[Occurrence, list]]) -> List[PackagePlan]:
	"""Minimum exact cover of a header group by delimiter choices.

	Eight contracts are possible.  A single DP over the 8-bit mask of used
	contracts costs O(claims x 8 x 8), so hundreds of interleaved claims stay
	cheap.  Ties prefer fewer extra empty components, then fewer empty fields.
	"""
	header = records[0][0].header
	candidates = [DelimiterChoice(e, c) for e in ELEMENT_CANDIDATES for c in COMPONENT_CANDIDATES]
	tables = []
	for occurrence, options in records:
		table = {choice: (header_extras, body) for choice, header_extras, body in options}
		tables.append((occurrence, table))

	bit_for = {choice: 1 << index for index, choice in enumerate(candidates)}
	dp = {0: (0, 0)}
	for occurrence, table in tables:
		nxt = {}
		for mask, (components, fields) in dp.items():
			for choice, (header_extras, body) in table.items():
				c = components + sum(item.components for item in header_extras) \
					+ sum(item.components for item in body)
				f = fields + sum(item.fields for item in header_extras) \
					+ sum(item.fields for item in body)
				new_mask = mask | bit_for[choice]
				current = nxt.get(new_mask)
				if current is None or (c, f) < current:
					nxt[new_mask] = (c, f)
		if not nxt:
			return []
		dp = nxt

	best_key = None
	best_mask = None
	for mask, (components, fields) in dp.items():
		key = (bin(mask).count('1'), components, fields)
		if best_key is None or key < best_key:
			best_key = key
			best_mask = mask

	packages = []
	for index, choice in enumerate(candidates):
		if not (best_mask & (1 << index)):
			continue
		occurrences = []
		header_extras = None
		bodies = []
		for occurrence, table in tables:
			if choice not in table:
				continue
			occurrences.append(occurrence)
			extras, body = table[choice]
			if header_extras is None:
				header_extras = extras
			bodies.append(body)
		if occurrences:
			packages.append(PackagePlan(choice, occurrences, header,
										list(header_extras), bodies))
	return packages


def _signature_conflict(occurrence: Occurrence, signature) -> Blocker:
	return Blocker(
		icn=occurrence.icn,
		source=occurrence.source,
		identifier='CLP',
		segment_text=repr(occurrence.segments[0].canonical()),
		legacy_fields=legacy_projection(occurrence.segments[0]),
		reason=(f'ICN is already signed as {signature.key[:12]} with different content; '
				'existing acceptance cannot be displaced by republishing'),
	)


def _duplicate_conflict(occurrence: Occurrence, first: Occurrence) -> Blocker:
	return Blocker(
		icn=occurrence.icn,
		source=occurrence.source,
		identifier='CLP',
		segment_text=repr(occurrence.segments[0].canonical()),
		legacy_fields=(),
		reason=(f'duplicate occurrence in {first.source} differs; original parent service, '
				'amounts, modifiers and references must agree'),
	)


# ---------------------------------------------------------------------------
# Emission
# ---------------------------------------------------------------------------

def _clean(value: str, width: int, element: str, component: str) -> str:
	value = ''.join(ch for ch in (value or '') if ch not in f'{element}{component}~')
	return value[:width].ljust(width)


def build_isa(isa: Sequence[str], choice: DelimiterChoice, control: int) -> str:
	fields = list(isa)
	while len(fields) < 17:
		fields.append('')
	fields = fields[:17]
	element = choice.element
	repetition = next(char for char in COMPONENT_CANDIDATES if char != choice.component)
	values = [
		'ISA', '00', ' ' * 10, '00', ' ' * 10, 'ZZ',
		_clean(fields[6], 15, element, choice.component),
		'ZZ', _clean(fields[8], 15, element, choice.component),
		(fields[9].strip() or '260101')[:6].ljust(6),
		(fields[10].strip() or '1200')[:4].ljust(4),
		repetition, '00501', f'{control % 10 ** CONTROL_DIGITS:09d}', '0', 'T',
		choice.component,
	]
	header = element.join(values)
	if len(header) != 105:
		raise ValueError(f'ISA must be 105 bytes before the terminator, got {len(header)}')
	return header


def gs_date(isa_date: str) -> str:
	value = (isa_date or '').strip()
	if len(value) == 6 and value.isdigit():
		return '20' + value
	if len(value) == 8 and value.isdigit():
		return value
	return '20260101'


def _paid_total(occurrences: Sequence[Occurrence]) -> Decimal:
	total = Decimal('0')
	for occurrence in occurrences:
		for segment in occurrence.segments:
			if segment.identifier == 'CLP' and len(segment.tokens) > 4:
				# CLP*marker*status*charge*paid -> element 4 is token 3
				total += Decimal(segment.tokens[3].parts[0] or '0')
	return total


def _replace(segment: Segment, index: int, value: str) -> Segment:
	tokens = list(segment.tokens)
	tokens[index] = Token((value,), False)
	return Segment(segment.identifier, tuple(tokens))


def _package_header(package: PackagePlan, control: int, paid: Decimal) -> List[Segment]:
	header = list(package.header)
	if header and header[0].identifier == 'ST':
		header[0] = _replace(header[0], 1, f'{control:09d}')
	for index, segment in enumerate(header):
		if segment.identifier == 'GS':
			header[index] = _replace(segment, 5, f'{control:09d}')
		elif segment.identifier == 'BPR' and len(segment.tokens) > 1:
			header[index] = _replace(segment, 1, f'{paid:.2f}')
	return header


def build_package(package: PackagePlan, control: int = 1,
				  terminator: str = DEFAULT_SEGMENT_TERMINATOR) -> bytes:
	choice = package.choice
	paid = _paid_total(package.occurrences)
	isa = build_isa(package.occurrences[0].isa, choice, control)
	header = _package_header(package, control, paid)
	segments = [isa]

	fields = isa.split(choice.element)
	segments.append(choice.element.join([
		'GS', 'HP', fields[6].strip(), fields[8].strip(),
		gs_date(fields[9]), fields[10], f'{control:09d}', 'X', TXN_SET_ID,
	]))
	for index, segment in enumerate(header):
		segments.append(render_segment(segment, choice, package.header_extras[index]))
	line = 0
	for occurrence, body_extras in zip(package.occurrences, package.body_extras):
		line += 1
		segments.append(f'LX{choice.element}{line}')
		for index, segment in enumerate(occurrence.segments):
			if segment.identifier == 'LX':
				continue
			segments.append(render_segment(segment, choice, body_extras[index]))

	se_index = len(segments) + 1
	segments.append(f'SE{choice.element}{se_index}{choice.element}{control:09d}')
	segments.append(f'GE{choice.element}1{choice.element}{control:09d}')
	segments.append(f'IEA{choice.element}1{choice.element}{control:09d}')
	return (terminator.join(segments) + terminator).encode('ascii', 'surrogateescape')


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

@dataclass
class DualReadResult:
	ok: bool
	mismatch: Optional[dict] = None


def _projection(segments: Sequence[Segment]):
	header, blocks = strip_envelope(segments)
	return ([tuple(s.canonical() for s in header)]
			+ [tuple(s.canonical() for s in block) for block in blocks])


def verify_dual(data: Union[str, bytes, bytearray]) -> DualReadResult:
	text = delimiters.decode(data)
	strict = _projection(read_strict_segments(text))
	legacy = _projection(read_legacy_segments(text))
	if len(strict) != len(legacy):
		return DualReadResult(False, {'reason': 'claim count differs',
									   'strict': len(strict), 'legacy': len(legacy)})
	for index, (left, right) in enumerate(zip(strict, legacy)):
		if left != right:
			for lseg, rseg in zip(left, right):
				if lseg != rseg:
					return DualReadResult(False, {'segment': index, 'strict': lseg,
												   'legacy': rseg})
			return DualReadResult(False, {'segment': index, 'strict': left, 'legacy': right})
	return DualReadResult(True)


def _trimmed(actual: Segment, expected: Segment):
	tokens = []
	for index, token in enumerate(actual.tokens):
		if index >= len(expected.tokens):
			break
		ref = expected.tokens[index]
		if token.composite and ref.composite:
			tokens.append(('C', token.parts[:len(ref.parts)]))
		else:
			tokens.append(token.canonical())
	return (actual.identifier, tuple(tokens))


def verify_claims(data: Union[str, bytes, bytearray],
				  occurrences: Sequence[Occurrence]) -> DualReadResult:
	text = delimiters.decode(data)
	_, blocks = strip_envelope(read_strict_segments(text))
	if len(blocks) != len(occurrences):
		return DualReadResult(False, {'reason': 'claim count differs',
									   'expected': len(occurrences), 'emitted': len(blocks)})
	for occurrence, block in zip(occurrences, blocks):
		if len(block) != len(occurrence.segments):
			return DualReadResult(False, {'reason': 'segment count differs',
										   'icn': occurrence.icn})
		for expected, actual in zip(occurrence.segments, block):
			if _trimmed(actual, expected) != expected.canonical():
				return DualReadResult(False, {'icn': occurrence.icn,
											   'expected': expected.canonical(),
											   'actual': _trimmed(actual, expected)})
	return DualReadResult(True)


def emit_packages(plan: PlanResult, directory: str, prefix: str = 'package',
				  manifest: bool = True) -> List[str]:
	if not plan.complete or plan.blockers:
		raise ValueError('cannot emit an incomplete plan: '
						 + '; '.join(str(item) for item in plan.blockers))
	os.makedirs(directory, exist_ok=True)
	paths = []
	entries = []
	for index, package in enumerate(plan.packages, start=1):
		data = build_package(package, control=index)
		dual = verify_dual(data)
		if not dual.ok:
			raise ValueError(f'package {index} does not reopen under both readers: {dual.mismatch}')
		claims = verify_claims(data, package.occurrences)
		if not claims.ok:
			raise ValueError(f'package {index} lost claim content: {claims.mismatch}')
		path = os.path.join(directory, f'{prefix}-{index:04d}.835')
		with open(path, 'wb') as handle:
			handle.write(data)
		paths.append(path)
		entries.append({
			'path': os.path.basename(path),
			'sha256': sha256_hex(data),
			'bytes': len(data),
			'element_separator': package.choice.element,
			'component_separator': package.choice.component,
			'claims': len(package.occurrences),
			'icns': [item.icn for item in package.occurrences],
			'empty_components': package.surplus_components,
			'empty_fields': package.surplus_fields,
		})
	if manifest:
		with open(os.path.join(directory, f'{prefix}-manifest.json'), 'w') as handle:
			json.dump({'packages': entries}, handle, indent=2, sort_keys=True)
	return paths


# ---------------------------------------------------------------------------
# Signed bytes and revision audit
# ---------------------------------------------------------------------------

@dataclass
class Signature:
	key: str
	volume: str
	icns: Tuple[str, ...]
	digests: Tuple[Tuple[str, str], ...]
	extras: Dict[str, Extras]
	surplus_fields: int = 0
	surplus_components: int = 0
	path: Optional[str] = None
	data: Optional[bytes] = None

	def digest_for(self, icn: str) -> Optional[str]:
		return dict(self.digests).get(icn)


@dataclass
class AuditEntry:
	key: str
	volume: str
	valid: bool
	reason: str


@dataclass
class AuditReport:
	entries: List[AuditEntry] = field(default_factory=list)

	@property
	def valid_signatures(self) -> List[str]:
		return [entry.key for entry in self.entries if entry.valid]

	@property
	def invalid_signatures(self) -> List[str]:
		return [entry.key for entry in self.entries if not entry.valid]

	@property
	def summary(self) -> dict:
		return {'valid': len(self.valid_signatures), 'invalid': len(self.invalid_signatures)}


class SignatureConflict(ValueError):
	pass


def measured_extras(data: Union[str, bytes, bytearray]) -> Dict[str, Extras]:
	"""Per-identifier maximum trailing empty fields/components in the bytes.

	Only trailing empties are counted, because those are the only padding this
	packager ever adds.  Interior empty elements belong to the original claim.
	The count is kept as an ``Extras`` with fields meaning empty elements.
	"""
	text = delimiters.decode(data)
	d = delimiters.discover(text)
	result: Dict[str, Extras] = {}
	for segment in read_segments(text, d.element, d.component, d.terminator):
		fields = 0
		for token in reversed(segment.tokens):
			if is_empty(token):
				fields += 1
			else:
				break
		components = 0
		if segment.tokens and segment.tokens[0].composite:
			for part in reversed(segment.tokens[0].parts):
				if part == '':
					components += 1
				else:
					break
		previous = result.get(segment.identifier, Extras())
		result[segment.identifier] = Extras(max(previous.fields, fields),
											max(previous.components, components))
	return result


class SignatureLedger:
	"""Append-only record of accepted package bytes.

	Nothing here can remove an earlier signature.  A package that repeats an
	ICN with different content is rejected, because an existing acceptance
	cannot be cleared by republishing a conflict.
	"""

	def __init__(self):
		self._signatures: Dict[str, Signature] = {}
		self._by_icn: Dict[str, Tuple[str, List[Signature]]] = {}

	def __len__(self) -> int:
		return len(self._signatures)

	def signatures(self) -> List[Signature]:
		return list(self._signatures.values())

	def register(self, data, volume: str = None, allowance=None) -> Signature:
		raw = data.encode('ascii', 'surrogateescape') \
			if not isinstance(data, (bytes, bytearray)) else bytes(data)
		parsed = read_volume(raw, name=volume or 'signed')
		key = sha256_hex(raw)
		if key in self._signatures:
			return self._signatures[key]
		extras = normalise_allowance(allowance) if allowance else measured_extras(raw)
		if allowance:
			extras = {identifier: Extras(value.empty_fields, value.empty_components)
					  for identifier, value in extras.items()}
		signature = Signature(
			key=key,
			volume=volume or 'signed',
			icns=tuple(item.icn for item in parsed.occurrences),
			digests=tuple((item.icn, item.digest) for item in parsed.occurrences),
			extras=dict(extras),
			surplus_fields=sum(value.fields for value in extras.values()),
			surplus_components=sum(value.components for value in extras.values()),
			data=raw,
		)
		d = delimiters.discover(raw)
		contract = f'{d.element}/{d.component}'
		self._signatures[key] = signature
		for icn in signature.icns:
			self._by_icn.setdefault(icn, (contract, []))[1].append(signature)
		return signature

	def register_file(self, path: str, volume: str = None, allowance=None) -> Signature:
		with open(path, 'rb') as handle:
			raw = handle.read()
		signature = self.register(raw, volume or os.path.basename(path), allowance)
		signature.path = path
		signature.data = None
		return signature

	def find(self, icn: str) -> Optional[Signature]:
		entry = self._by_icn.get(icn)
		return entry[1][0] if entry else None

	def matches(self, occurrence: Occurrence) -> bool:
		entry = self._by_icn.get(occurrence.icn)
		if not entry:
			return False
		return any(item.digest_for(occurrence.icn) == occurrence.digest for item in entry[1])

	def conflict_for(self, occurrence: Occurrence) -> Optional[Signature]:
		entry = self._by_icn.get(occurrence.icn)
		if not entry:
			return None
		if any(item.digest_for(occurrence.icn) == occurrence.digest for item in entry[1]):
			return None
		return entry[1][0]

	def publish(self, data, volume: str, allowance=None) -> Signature:
		dual = verify_dual(data)
		if not dual.ok:
			raise SignatureConflict(f'package is not dual-readable: {dual.mismatch}')
		raw = data.encode('ascii', 'surrogateescape') \
			if not isinstance(data, (bytes, bytearray)) else bytes(data)
		parsed = read_volume(raw, name=volume)
		for occurrence in parsed.occurrences:
			conflict = self.conflict_for(occurrence)
			if conflict is not None:
				raise SignatureConflict(
					f'ICN {occurrence.icn} is already signed as {conflict.key[:12]} '
					'with different content; existing signatures cannot be republished away')
		return self.register(data, volume=volume, allowance=allowance)

	def revise(self, volume: str, allowance) -> AuditReport:
		"""Audit every signature against a revised allowance for one volume."""
		policy = normalise_allowance(allowance)
		report = AuditReport()
		for signature in self._signatures.values():
			raw = signature.data
			if raw is None and signature.path:
				with open(signature.path, 'rb') as handle:
					raw = handle.read()
			if raw is None:
				report.entries.append(AuditEntry(signature.key, signature.volume, False,
												 'signed bytes unavailable'))
				continue
			dual = verify_dual(raw)
			if not dual.ok:
				report.entries.append(AuditEntry(signature.key, signature.volume, False,
												 'signed bytes no longer reopen under both readers'))
				continue

			# A revised volume is audited against the revision.  Every other
			# volume keeps the allowance it was signed under, so unrelated
			# signatures are not disturbed by this volume's change.
			if signature.volume == volume:
				applicable = policy
				label = 'revised allowance'
			else:
				applicable = signature.allowance
				label = 'signing allowance'

			actual = measured_extras(raw)
			# Only identifiers covered by the policy are audited; other
			# segments may legitimately carry interior or trailing empties
			# that are part of the original claim, not package padding.
			for identifier in set(applicable):
				value = actual.get(identifier, Extras())
				allowed = allowance_for(applicable, identifier)
				if value.fields > allowed.empty_fields or value.components > allowed.empty_components:
					report.entries.append(AuditEntry(
						signature.key, signature.volume, False,
						f'{identifier} surplus exceeds {label}'))
					break
			else:
				report.entries.append(AuditEntry(signature.key, signature.volume, True, 'valid'))
		return report
