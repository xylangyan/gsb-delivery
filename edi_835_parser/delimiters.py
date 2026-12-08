"""Delimiter discovery and strict (source-contract) splitting context.

The original parser guesses a separator per segment by counting candidate
characters.  That behaviour is intentionally preserved for the legacy reader.
A source-contract reader instead uses the separators declared in the ISA
header.  Both readers share the same segment classes; this module supplies the
context variables that let the strict reader override the guess without
changing the default legacy path.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Union

ELEMENT_CANDIDATES = ('*', '|')
COMPONENT_CANDIDATES = ('^', ':', '>', '<')


strict_mode: ContextVar[bool] = ContextVar('edi835_strict_mode', default=False)
element_separator: ContextVar[str] = ContextVar('edi835_element_separator', default='*')
component_separator: ContextVar[str] = ContextVar('edi835_component_separator', default=':')
segment_terminator: ContextVar[str] = ContextVar('edi835_segment_terminator', default='~')


@dataclass(frozen=True)
class Delimiters:
	element: str
	component: str
	repetition: str
	terminator: str


@contextmanager
def strict_delimiters(element: str, component: str, terminator: str = '~'):
	"""Activate source-contract splitting for the duration of the block."""
	tokens = (
		strict_mode.set(True),
		element_separator.set(element),
		component_separator.set(component),
		segment_terminator.set(terminator),
	)
	try:
		yield
	finally:
		component_separator.reset(tokens[2])
		element_separator.reset(tokens[1])
		strict_mode.reset(tokens[0])
		segment_terminator.reset(tokens[3])


def decode(data: Union[str, bytes, bytearray]) -> str:
	if isinstance(data, str):
		return data
	try:
		return bytes(data).decode('ascii')
	except UnicodeDecodeError:
		return bytes(data).decode('utf-8')


def discover(data: Union[str, bytes, bytearray]) -> Delimiters:
	"""Read the four delimiters from a fixed-width ISA header.

	X12 places the element separator at offset 3 and the component separator
	at offset 104, immediately before the segment terminator at offset 105.
	An interchange without an ISA header (a bare ST transaction) cannot declare
	its contract; the conventional X12 defaults are returned instead.
	"""
	text = decode(data)

	if not text.startswith('ISA'):
		return Delimiters('*', ':', '^', '~')

	if len(text) < 106:
		raise ValueError('an EDI interchange must start with a 106 byte ISA header')

	element = text[3]
	repetition = text[82]
	component = text[104]
	terminator = text[105]

	if element in '\r\n' or terminator in '\r\n':
		raise ValueError('ISA header does not declare usable delimiters')

	return Delimiters(element, component, repetition, terminator)


def strict_tokens(segment: str, element: str) -> list:
	return segment.split(element)


def legacy_tokens(segment: str) -> list:
	"""The unmodified legacy segment splitter, for diagnostics and checks."""
	asterisk = '*'
	pipe = '|'

	asterisk_count = len(segment.split(asterisk))
	pipe_count = len(segment.split(pipe))

	if asterisk_count > pipe_count:
		return segment.split(asterisk)
	return segment.split(pipe)


def legacy_component_delimiter(composite: str) -> str:
	"""The unmodified legacy component splitter, for diagnostics and checks."""
	counts = {candidate: composite.count(candidate) for candidate in COMPONENT_CANDIDATES}
	best = max(counts.values()) if counts else 0
	for candidate in COMPONENT_CANDIDATES:
		if counts[candidate] == best:
			return candidate
	return '^'
