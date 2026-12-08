from typing import List

from edi_835_parser import delimiters


def split_element(segment: str) -> List[str]:
	"""different payers use different characters to delineate sub-elements"""
	if delimiters.strict_mode.get():
		return segment.split(delimiters.component_separator.get())

	return segment.split(_identify_delim(segment))


def _identify_delim(segment: str) -> str:
	delim_candidates = ['^', ':', '>', '<']

	value_counts = {delim: segment.count(delim) for delim in delim_candidates}
	delim = max(value_counts, key=value_counts.get)

	return delim
