"""Build the two-group archive described in the reconciliation brief."""

from typing import List, Tuple

CRLF = '\r\n'


def seg(*elements: str) -> str:
	return '*'.join(elements) + '~'


def claim(control: str, amount: str, clp_id: str, payer: str = 'PAYER ONE', se_control: str = None,
		  se_count: str = '5') -> str:
	if se_control is None:
		se_control = control

	return (
		seg('ST', '835', control) + CRLF
		+ seg('BPR', 'I', amount, 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', payer, 'XX', '111') + CRLF
		+ seg('CLP', clp_id, '1', amount, amount) + CRLF
		+ seg('SE', se_count, se_control) + CRLF
	)


def first_group() -> str:
	# SE01 says 8 although the transaction has 5 segments, and SE02 is right.
	bad = (
		seg('ST', '835', '0001') + CRLF
		+ seg('BPR', 'I', '40.00', 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', 'PAYER ONE', 'XX', '111') + CRLF
		+ seg('CLP', 'C001', '1', '40.00', '40.00') + CRLF
		+ seg('SE', '8', '0001') + CRLF
	)
	good = claim('0002', '25.00', 'C002', payer='PAYER TWO', se_control='0002')
	return (
		seg('GS', 'HP', 'SENDER', 'RECEIVER', '20260101', '1200', '1', 'X', '005010X221A1') + CRLF
		+ bad + good
		+ seg('GE', '2', '1') + CRLF
	)


def second_group_parts():
	start = (
		seg('GS', 'HP', 'SENDER', 'RECEIVER', '20260101', '1200', '2', 'X', '005010X221A1') + CRLF
		+ claim('0100', '10.00', 'C100')
		+ (
			seg('ST', '835', '0101') + CRLF
			+ seg('BPR', 'I', '30.00', 'C', 'ACH') + CRLF
			+ seg('N1', 'PR', 'PAYER ONE', 'XX', '111') + CRLF
			+ seg('CLP', 'C101', '1', '30.00', '30.00') + CRLF
		)
	)

	a2 = (
		seg('SE', '5', '0101') + CRLF
		+ seg('ST', '835', '0102') + CRLF
		+ seg('BPR', 'I', '70.00', 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', 'PAYER ONE', 'XX', '111') + CRLF
		+ seg('CLP', 'C102', '1', '70.00', '70.00')
	)
	a1 = '\n\n' + '\n' * (len(a2) - 2)

	b1 = (
		seg('SE', '5', '0101') + CRLF
		+ seg('ST', '835', '0103') + CRLF
		+ seg('BPR', 'I', '80.00', 'C', 'ACH') + CRLF
		+ seg('N1', 'PR', 'PAYER ONE', 'XX', '111') + CRLF
		+ seg('CLP', 'C103', '1', '80.00', '80.00') + CRLF
		+ seg('SE', '5', '0103')
	)
	head = seg('SE', '5', '0102') + CRLF
	b2 = head + '\n' * (len(b1) - len(head))

	return start, a1, a2, b1, b2


def build_archive(second_b1: str = None) -> Tuple[str, dict]:
	"""Return the archive text and byte spans of dispute A and B."""
	isa = (
		'ISA*00*          *00*          *ZZ*SENDER         *ZZ*RECEIVER       '
		'*260101*1200*^*00501*000000001*0*P*>~'
	)
	iea = seg('IEA', '1', '000000001')

	start, a1, a2, b1, b2 = second_group_parts()
	if second_b1 is not None:
		b1 = second_b1
		head = seg('SE', '5', '0102') + CRLF
		b2 = head + '\n' * (len(b1) - len(head))

	prefix = isa + first_group() + start
	a_start = len(prefix)
	b_start = a_start + len(a1)
	text = prefix + a1 + b1 + seg('GE', '3', '2') + CRLF + iea

	return text, {
		'A': (a_start, a_start + len(a1), a1, a2),
		'B': (b_start, b_start + len(b1), b2, b1),
	}


def b_without_0103() -> str:
	start, a1, a2, b1, b2 = second_group_parts()
	return seg('SE', '5', '0101') + CRLF + '\n' * (len(a2) - len(seg('SE', '5', '0101') + CRLF))
