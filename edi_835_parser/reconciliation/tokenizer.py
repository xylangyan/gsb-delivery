from dataclasses import dataclass
from typing import List, Optional, Tuple

from edi_835_parser.reconciliation.model import SegmentRef


class TokenizeError(ValueError):

	def __init__(self, start: int, end: int, message: str = 'unterminated segment'):
		super().__init__(message)
		self.start = start
		self.end = end


@dataclass(frozen=True)
class Token:
	identifier: str
	raw: bytes
	start: int
	end: int
	elements: Tuple[str, ...]
	disputed: bool = False

	def element(self, index: int) -> Optional[str]:
		if index < len(self.elements):
			return self.elements[index]
		return None

	def as_ref(self) -> SegmentRef:
		return SegmentRef(
			identifier=self.identifier,
			raw=self.raw.decode('ascii', errors='replace'),
			start=self.start,
			end=self.end,
		)

	def with_offset(self, offset: int) -> 'Token':
		return Token(
			self.identifier,
			self.raw,
			self.start + offset,
			self.end + offset,
			self.elements,
			self.disputed,
		)

	def as_disputed(self) -> 'Token':
		return Token(
			self.identifier,
			self.raw,
			self.start,
			self.end,
			self.elements,
			True,
		)


def tokenize(data: bytes, start: int = 0, end: Optional[int] = None, offset: int = 0) -> List[Token]:
	"""Split ``data[start:end]`` into segments.

	Line breaks between segments are separators, not part of a segment.
	A segment's range starts at its first element byte and ends immediately
	after its terminating ``~``.
	"""
	if end is None:
		end = len(data)

	tokens: List[Token] = []
	cursor = start

	while cursor < end:
		while cursor < end and data[cursor] in (13, 10):
			cursor += 1

		if cursor >= end:
			break

		terminator = data.find(b'~', cursor, end)
		if terminator < 0:
			leftover = data[cursor:end].strip(b'\r\n')
			if leftover:
				raise TokenizeError(cursor + offset, end + offset)
			break

		raw = data[cursor:terminator + 1]
		body = raw[:-1]
		elements = tuple(body.split(b'*'))
		identifier = _clean(elements[0])
		tokens.append(Token(
			identifier=identifier,
			raw=raw,
			start=cursor + offset,
			end=terminator + 1 + offset,
			elements=tuple(_clean(element) for element in elements),
		))
		cursor = terminator + 1

	return tokens


def _clean(value: bytes) -> str:
	return value.decode('ascii', errors='replace').replace('\r', '').replace('\n', '')
