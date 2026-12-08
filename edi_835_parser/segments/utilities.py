from typing import List, Optional

from edi_835_parser import delimiters


def split_segment(segment: str) -> List[str]:
	"""different payers use different characters to delineate elements"""
	if delimiters.strict_mode.get():
		return delimiters.strict_tokens(segment, delimiters.element_separator.get())

	return delimiters.legacy_tokens(segment)


def find_identifier(segment) -> str:
	segment = split_segment(segment)
	return segment[0]

def get_element(segment: List[str], index: int, default=None) -> Optional[str]:
	element = default
	if index < len(segment):
		element = segment[index]

	return element
