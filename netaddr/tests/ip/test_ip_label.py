import pytest

from netaddr import (
    IPAddress,
    IPNetwork,
    LabelTable,
    NetworkRule,
)
from netaddr.ip.label import fold_network, split_network, normalize_address

RULES = [
    NetworkRule('M', '192.0.2.0/29', 'feed', 'M'),
    NetworkRule('N', '192.0.2.2/31', 'feed', 'N'),
    NetworkRule('Q', '::ffff:192.0.2.3/128', 'feed', 'Q'),
]


def build():
    table = LabelTable(RULES)
    return table


def rows(receiver, **kwargs):
    return [(str(net), label) for net, label in receiver.label_table(**kwargs)]


def test_mapped_folding_only_for_mapped_block():
    assert str(fold_network(IPNetwork('::ffff:192.0.2.3/128'))) == '192.0.2.3/32'
    assert str(fold_network(IPNetwork('::ffff:192.0.2.0/120'))) == '192.0.2.0/24'
    assert str(fold_network(IPNetwork('::192.0.2.3/128'))) == '::192.0.2.3/128'
    assert str(fold_network(IPNetwork('2001:db8::/32'))) == '2001:db8::/32'


def test_split_of_network_spanning_mapped_block():
    parts = split_network(IPNetwork('::/0'))
    assert [str(part) for part in parts] == ['0.0.0.0/0', '::/0']

    parts = split_network(IPNetwork('::ffff:192.0.2.0/120'))
    assert [str(part) for part in parts] == ['192.0.2.0/24']

    parts = split_network(IPNetwork('::/80'))
    assert [str(part) for part in parts] == ['0.0.0.0/0', '::/80']


def test_normalize_address_keeps_non_mapped_family():
    assert str(normalize_address(IPAddress('::ffff:192.0.2.3'))) == '192.0.2.3'
    assert str(normalize_address(IPAddress('::192.0.2.3'))) == '::192.0.2.3'
    assert normalize_address(IPAddress('192.0.2.3')).version == 4
    assert normalize_address(IPAddress('::192.0.2.3')).version == 6


def test_sample_receiver_a():
    table = build()
    receiver = table.receiver('A', allow=['M', 'N', 'Q'])

    assert rows(receiver) == [
        ('192.0.2.0/31', 'M'),
        ('192.0.2.2/32', 'N'),
        ('192.0.2.3/32', 'Q'),
        ('192.0.2.4/30', 'M'),
    ]
    assert receiver.lookup('192.0.2.2').as_tuple() == ('N', 'N')
    assert receiver.lookup('192.0.2.3').as_tuple() == ('Q', 'Q')
    assert receiver.lookup('::ffff:192.0.2.3').as_tuple() == ('Q', 'Q')


def test_sample_receiver_b_merges_same_label():
    table = build()
    receiver = table.receiver('B', allow=['M', 'N'], deny=['Q'])

    assert rows(receiver) == [
        ('192.0.2.0/31', 'M'),
        ('192.0.2.2/31', 'N'),
        ('192.0.2.4/30', 'M'),
    ]


def test_revoking_q_updates_only_affected_cell_and_merges():
    table = build()
    receiver = table.receiver('A', allow=['M', 'N', 'Q'])
    receiver.revoke('Q')

    assert receiver.version == 1
    assert rows(receiver) == [
        ('192.0.2.0/31', 'M'),
        ('192.0.2.2/31', 'N'),
        ('192.0.2.4/30', 'M'),
    ]
    assert rows(receiver.snapshot(0)) == [
        ('192.0.2.0/31', 'M'),
        ('192.0.2.2/32', 'N'),
        ('192.0.2.3/32', 'Q'),
        ('192.0.2.4/30', 'M'),
    ]


def test_diff_over_small_range_does_not_touch_unrelated():
    table = build()
    receiver = table.receiver('A', allow=['M', 'N', 'Q'])
    receiver.revoke('Q')

    changes = list(receiver.diff(0, 1, network=IPNetwork('192.0.2.2/31')))
    assert len(changes) == 1
    change = changes[0]
    assert str(change.cidrs[0]) == '192.0.2.3/32'
    assert (change.old_rule_number, change.old_label) == ('Q', 'Q')
    assert (change.new_rule_number, change.new_label) == ('N', 'N')
    assert change.old_rule.cidr == '::ffff:192.0.2.3/128'
    assert change.new_rule.cidr == '192.0.2.2/31'


def test_evidence_points_back_to_original_rule():
    table = build()
    receiver = table.receiver('A', allow=['M', 'N', 'Q'])

    evidence = receiver.evidence()
    assert [(str(item.network), item.label, item.rule_number) for item in evidence] == [
        ('192.0.2.0/31', 'M', 'M'),
        ('192.0.2.2/32', 'N', 'N'),
        ('192.0.2.3/32', 'Q', 'Q'),
        ('192.0.2.4/30', 'M', 'M'),
    ]
    assert evidence[2].source == 'feed'
    assert evidence[2].rule_cidr == '::ffff:192.0.2.3/128'
    assert evidence[2].folded_cidr == '192.0.2.3/32'


def test_non_mapped_compat_notation_stays_ipv6():
    table = build()
    table.add_rule(NetworkRule('R', '::192.0.2.0/120', 'feed', 'R'))
    receiver = table.receiver('A', allow=['M', 'N', 'Q', 'R'])

    assert receiver.lookup('::192.0.2.3').as_tuple() == ('R', 'R')
    assert receiver.lookup('192.0.2.3').as_tuple() == ('Q', 'Q')
    assert rows(receiver) == [
        ('192.0.2.0/31', 'M'),
        ('192.0.2.2/32', 'N'),
        ('192.0.2.3/32', 'Q'),
        ('192.0.2.4/30', 'M'),
        ('::192.0.2.0/120', 'R'),
    ]


def test_same_label_adjacent_regions_still_distinguish_rules():
    table = LabelTable(
        [
            NetworkRule('S1', '198.51.100.0/25', 'feed', 'S'),
            NetworkRule('S2', '198.51.100.128/25', 'feed', 'S'),
        ]
    )
    receiver = table.receiver('R')

    assert rows(receiver) == [('198.51.100.0/24', 'S')]
    assert receiver.lookup('198.51.100.1').as_tuple() == ('S', 'S1')
    assert receiver.lookup('198.51.100.200').as_tuple() == ('S', 'S2')
    assert [
        (str(item.network), item.label, item.rule_number)
        for item in receiver.evidence()
    ] == [
        ('198.51.100.0/25', 'S', 'S1'),
        ('198.51.100.128/25', 'S', 'S2'),
    ]


def test_tie_break_uses_declared_signoff_order():
    table = LabelTable(
        [
            NetworkRule('X', '203.0.113.0/24', 'feed', 'X', signoff=20),
            NetworkRule('Y', '203.0.113.0/24', 'feed', 'Y', signoff=10),
        ]
    )
    receiver = table.receiver('R')

    assert receiver.lookup('203.0.113.1').as_tuple() == ('Y', 'Y')

    table = LabelTable(
        [
            NetworkRule('X', '203.0.113.0/24', 'feed', 'X', signoff=10),
            NetworkRule('Y', '203.0.113.0/24', 'feed', 'Y', signoff=20),
        ]
    )
    assert table.receiver('R').lookup('203.0.113.1').as_tuple() == ('X', 'X')


def test_specificity_after_folding_decides():
    table = LabelTable(
        [
            NetworkRule('V4', '192.0.2.0/24', 'feed', 'A'),
            NetworkRule('MAP', '::ffff:192.0.2.0/121', 'feed', 'B', signoff=0),
        ]
    )
    receiver = table.receiver('R')

    assert receiver.lookup('192.0.2.1').as_tuple() == ('B', 'MAP')
    assert receiver.lookup('192.0.2.200').as_tuple() == ('A', 'V4')


def test_uncovered_space_is_explicitly_unlabeled():
    table = build()
    receiver = table.receiver('A', allow=['M', 'N', 'Q'])
    receiver.revoke('Q')

    assert receiver.label_of('198.51.100.1') is None
    assert receiver.lookup('198.51.100.1').covered is False

    unlabeled = receiver.unlabeled(network=IPNetwork('192.0.2.0/28'))
    assert unlabeled == [IPNetwork('192.0.2.8/29')]


def test_spanning_rule_is_lossless_across_both_families():
    table = LabelTable([NetworkRule('ALL', '::/0', 'feed', 'Z')])
    receiver = table.receiver('R')

    assert rows(receiver) == [('0.0.0.0/0', 'Z'), ('::/0', 'Z')]
    assert receiver.lookup('8.8.8.8').as_tuple() == ('Z', 'ALL')
    assert receiver.lookup('2001:db8::1').as_tuple() == ('Z', 'ALL')
    assert receiver.lookup('::192.0.2.3').as_tuple() == ('Z', 'ALL')
    assert receiver.lookup('::ffff:192.0.2.3').as_tuple() == ('Z', 'ALL')
    assert receiver.unlabeled() == []


def test_rule_replacement_recompiles_and_diffs():
    table = LabelTable([NetworkRule('M', '192.0.2.0/29', 'feed', 'M')])
    receiver = table.receiver('R')
    assert rows(receiver) == [('192.0.2.0/29', 'M')]

    table.replace_rule('M', label='M2')
    assert rows(receiver) == [('192.0.2.0/29', 'M2')]
    changes = list(receiver.diff(0, 1))
    assert len(changes) == 1
    assert (changes[0].old_label, changes[0].new_label) == ('M', 'M2')

    table.replace_rule('M', signoff=5)
    assert rows(receiver) == [('192.0.2.0/29', 'M2')]


def test_unknown_rules_and_sources_are_rejected():
    table = build()
    with pytest.raises(KeyError):
        table.receiver('A', allow=['missing'])
    with pytest.raises(KeyError):
        table.receiver('A', sources=['missing'])
    with pytest.raises(ValueError):
        table.add_rule(NetworkRule('M', '192.0.2.0/29', 'feed', 'M'))
