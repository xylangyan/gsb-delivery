"""Dual-reader entry points for EDI 835 interchange packages.

``parse`` keeps the original legacy behaviour: every segment separator is
guessed independently by counting ``*`` and ``|`` candidates.  ``parse_strict``
reads the same bytes with the separators declared in the ISA header, so a
package can be verified once for the source contract and once for the legacy
reader without either side altering the shipped bytes.
"""
import os
from typing import List
from warnings import warn

from edi_835_parser import delimiters


def _transaction_set():
	from edi_835_parser.transaction_set.transaction_set import TransactionSet
	return TransactionSet


def _transaction_sets():
	from edi_835_parser.transaction_set.transaction_sets import TransactionSets
	return TransactionSets


def parse(path: str, debug: bool = False):
	if path and path[0] == '~':
		path = os.path.expanduser(path)

	TransactionSet = _transaction_set()
	transaction_sets = []
	if os.path.isdir(path):
		files = _find_edi_835_files(path)
		for file in files:
			file_path = f'{path}/{file}'
			if debug:
				transaction_set = TransactionSet.build(file_path)
				transaction_sets.append(transaction_set)
			else:
				try:
					transaction_set = TransactionSet.build(file_path)
					transaction_sets.append(transaction_set)
				except Exception as e:
					warn(f'Failed to build a transaction set from {file_path} with error: {e}')
	else:
		transaction_set = TransactionSet.build(path)
		transaction_sets.append(transaction_set)

	return _transaction_sets()(transaction_sets)


def parse_strict(input, debug: bool = False):
	"""Parse bytes according to the delimiters declared in the ISA header.

	``input`` may be a path, a directory of files, raw ``bytes`` or text.
	The legacy reader is unaffected because the override is scoped to this
	call through a context variable.
	"""
	transaction_sets = []
	if isinstance(input, (str, bytes, bytearray)) and _is_path(input):
		path = os.path.expanduser(input)
		if os.path.isdir(path):
			files = _find_edi_835_files(path)
			for file in files:
				file_path = f'{path}/{file}'
				try:
					transaction_sets.append(_build_strict_file(file_path))
				except Exception as e:
					if debug:
						raise
					warn(f'Failed to build a transaction set from {file_path} with error: {e}')
		else:
			transaction_sets.append(_build_strict_file(path))
	else:
		text = delimiters.decode(input)
		transaction_sets.append(_build_strict_text(text))

	return _transaction_sets()(transaction_sets)


def _is_path(input) -> bool:
	text = input if isinstance(input, str) else delimiters.decode(input)
	head = text.lstrip()
	if head.startswith('ISA') or head.startswith('ST') or head.startswith('GS'):
		return False
	return os.path.exists(os.path.expanduser(text))


def _build_strict_text(text: str, file_path: str = None):
	TransactionSet = _transaction_set()
	d = delimiters.discover(text)
	with delimiters.strict_delimiters(d.element, d.component, d.terminator):
		return TransactionSet.build_text(text, file_path)


def _build_strict_file(file_path: str):
	with open(file_path, 'rb') as f:
		raw = f.read()
	return _build_strict_text(delimiters.decode(raw), file_path)


def _find_edi_835_files(path: str) -> List[str]:
	files = []
	for file in os.listdir(path):
		if file.endswith('.txt') or file.endswith('.835') or file.endswith('.DAT'):
			files.append(file)

	return files


def main():
	data = parse('~/Desktop/eobs').to_dataframe()
	data.to_csv('~/Desktop/transaction_sets.csv')


if __name__ == '__main__':
	main()
