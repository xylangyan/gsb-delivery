import os
from typing import Iterable, List, Optional, Sequence, Tuple

from edi_835_parser.reconciliation.model import ConfirmedSpan, DisputedSpan, _as_bytes


def read_archive(source) -> Tuple[bytes, str]:
	"""Return ``(bytes, display_path)`` for a path, bytes, or text value."""
	if isinstance(source, (bytes, bytearray)):
		return bytes(source), '<bytes>'

	if isinstance(source, str):
		# A literal EDI document is accepted as well as a path.
		if not os.path.exists(source) and ('~' in source or 'GS*' in source):
			return source.encode('ascii'), '<string>'
		with open(source, 'rb') as stream:
			return stream.read(), source

	if hasattr(source, 'read'):
		data = source.read()
		if isinstance(data, str):
			data = data.encode('ascii')
		return bytes(data), getattr(source, 'name', '<stream>')

	raise TypeError(f'unsupported archive source {type(source)!r}')


def normalise_disputes(disputes) -> Tuple[DisputedSpan, ...]:
	if disputes is None:
		return ()

	if isinstance(disputes, DisputedSpan):
		disputes = [disputes]
	elif isinstance(disputes, dict):
		disputes = [disputes]

	normalised: List[DisputedSpan] = []
	for index, item in enumerate(disputes):
		normalised.append(_normalise_dispute(item, index))

	normalised.sort(key=lambda span: span.start)
	for left, right in zip(normalised, normalised[1:]):
		if left.range.intersects(right.range):
			raise ValueError(
				f'disputed spans {(left.start, left.end)} and '
				f'{(right.start, right.end)} overlap'
			)

	return tuple(normalised)


def _normalise_dispute(item, index: int) -> DisputedSpan:
	if isinstance(item, DisputedSpan):
		return item

	if isinstance(item, dict):
		start = _first(item, 'start', 'offset', 'begin')
		end = _first(item, 'end', 'stop', 'finish')
		readings = _first(item, 'readings', 'variants', 'alternatives', 'bytes')
		if readings is None:
			first = _first(item, 'a', 'reading_a', 'first', 'left')
			second = _first(item, 'b', 'reading_b', 'second', 'right')
			if first is not None and second is not None:
				readings = [first, second]

		label = item.get('label')
		return _build_dispute(start, end, readings, label, index)

	if isinstance(item, (tuple, list)):
		if len(item) == 4:
			start, end, first, second = item
			return _build_dispute(start, end, [first, second], None, index)

		if len(item) == 3:
			start, end, readings = item
			if isinstance(readings, (bytes, bytearray, str)):
				raise TypeError(
					'a three-item dispute needs a sequence of readings; '
					'use (start, end, first, second) for two readings'
				)
			return _build_dispute(start, end, readings, None, index)

		if len(item) == 5:
			start, end, first, second, label = item
			return _build_dispute(start, end, [first, second], label, index)

	if all(hasattr(item, attribute) for attribute in ('start', 'end', 'readings')):
		return DisputedSpan(
			int(item.start),
			int(item.end),
			tuple(item.readings),
			getattr(item, 'label', None),
		)

	raise TypeError(f'unsupported disputed span {item!r}')


def _build_dispute(start, end, readings, label, index: int) -> DisputedSpan:
	if start is None or end is None:
		raise ValueError(f'disputed span {index} needs start and end offsets')
	if readings is None:
		raise ValueError(f'disputed span {index} needs readings')

	if isinstance(readings, (bytes, bytearray, str)):
		readings = [readings]

	return DisputedSpan(int(start), int(end), tuple(readings), label)


def normalise_confirmations(confirmations) -> Tuple[ConfirmedSpan, ...]:
	if confirmations is None:
		return ()

	if isinstance(confirmations, ConfirmedSpan):
		return (confirmations,)

	if isinstance(confirmations, dict):
		# A span-index map: {start: reading_index} or {start: reading}.
		items = []
		for start, value in confirmations.items():
			if isinstance(value, int):
				items.append((int(start), value))
			else:
				reading = _as_bytes(value)
				items.append(ConfirmedSpan(int(start), int(start) + len(reading), reading))
		return tuple(items)

	normalised = []
	for item in confirmations:
		if isinstance(item, ConfirmedSpan):
			normalised.append(item)
		elif isinstance(item, dict):
			start = int(_first(item, 'start', 'offset', 'begin'))
			reading = _first(item, 'reading', 'bytes', 'value', 'confirmed')
			end = _first(item, 'end', 'stop', 'finish')
			if reading is None:
				raise ValueError(f'confirmation {item!r} needs a reading')
			reading = _as_bytes(reading)
			if end is None:
				end = start + len(reading)
			normalised.append(ConfirmedSpan(start, int(end), reading, item.get('label')))
		elif isinstance(item, (tuple, list)):
			if len(item) == 3:
				normalised.append(ConfirmedSpan(int(item[0]), int(item[1]), item[2]))
			elif len(item) == 2:
				reading = _as_bytes(item[1])
				normalised.append(ConfirmedSpan(int(item[0]), int(item[0]) + len(reading), reading))
			else:
				raise TypeError(f'unsupported confirmation {item!r}')
		else:
			raise TypeError(f'unsupported confirmation {item!r}')

	return tuple(normalised)


def allowed_readings(dispute: DisputedSpan, confirmations: Sequence[ConfirmedSpan]):
	"""Return the reading indices compatible with every confirmation."""
	allowed = []
	for index, reading in enumerate(dispute.readings):
		ok = True
		for confirmation in confirmations:
			start = max(dispute.start, confirmation.start)
			end = min(dispute.end, confirmation.end)
			if start >= end:
				continue

			dispute_slice = reading[start - dispute.start:end - dispute.start]
			confirmed_slice = confirmation.reading[start - confirmation.start:end - confirmation.start]
			if dispute_slice != confirmed_slice:
				ok = False
				break

		if ok:
			allowed.append(index)

	return tuple(allowed)


def _first(mapping: dict, *keys):
	for key in keys:
		if key in mapping:
			return mapping[key]
	return None
