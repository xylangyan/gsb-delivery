"""Frozen copy of the original 1.8.0 split behavior, used only by tests.

These functions are copied from the initial repository snapshot so that tests
compare the packager against an oracle that is independent of the new
``delimiters`` helpers.
"""
from typing import List


def split_segment(segment: str) -> List[str]:
	asterisk = '*'
	pipe = '|'

	asterisk_segment_count = len(segment.split(asterisk))
	pipe_segment_count = len(segment.split(pipe))

	if asterisk_segment_count > pipe_segment_count:
		return segment.split(asterisk)
	else:
		return segment.split(pipe)


def split_element(segment: str) -> List[str]:
	delim_candidates = ['^', ':', '>', '<']
	value_counts = {delim: segment.count(delim) for delim in delim_candidates}
	delim = max(value_counts, key=value_counts.get)
	return segment.split(delim)


def project(segment: str) -> tuple:
	"""Mirror the original per-segment split without any component repair."""
	values = tuple(split_segment(segment))
	if values and values[0] == 'SVC' and len(values) > 1:
		component = tuple(split_element(values[1]))
		return values[:1] + component + values[2:]
	return values


def elements(svc_value: str) -> tuple:
	"""Mirror the original SVC composite parsing."""
	values = split_element(svc_value)
	qualifier = values[0]
	code = values[1] if len(values) > 1 else None
	modifier = values[2] if len(values) > 2 else None
	return (qualifier, code, modifier)
