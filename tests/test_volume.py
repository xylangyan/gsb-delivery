import pytest

import fdt
from fdt.misc import BoundedReader


def make_two_packages():
    first = fdt.build_package('alpha', 11, 4096)
    second = fdt.build_package('bravo', 22, 8192)
    return first, second


def test_packages_share_layout_but_not_content():
    first, second = make_two_packages()
    header_first = fdt.Header.parse(first)
    header_second = fdt.Header.parse(second)
    # the tricky case: identical structure offsets and in-table name position
    assert len(first) == len(second)
    assert header_first.off_dt_struct == header_second.off_dt_struct
    assert header_first.off_dt_strings == header_second.off_dt_strings
    assert header_first.off_mem_rsvmap == header_second.off_mem_rsvmap


def test_sequential_queries_are_isolated():
    first, second = make_two_packages()
    volume = fdt.DTBVolume.from_packages([first, second])

    result_first = volume.query(0, '/box', 'alpha')
    result_second = volume.query(1, '/box', 'bravo')

    assert result_first.package_index == 0
    assert result_first.property_path == '/box/alpha'
    assert result_first.property.name == 'alpha'
    assert result_first.property.value == 11
    assert result_first.reserve_entries == [{'address': 4096, 'size': 256}]

    assert result_second.package_index == 1
    assert result_second.property_path == '/box/bravo'
    assert result_second.property.name == 'bravo'
    assert result_second.property.value == 22
    assert result_second.reserve_entries == [{'address': 8192, 'size': 256}]

    # the earlier result must not gain the second package's reserve entry
    assert result_first.reserve_entries == [{'address': 4096, 'size': 256}]
    assert result_first.fdt.entries == [{'address': 4096, 'size': 256}]


def test_reverse_query_order_and_standalone_reopen():
    first, second = make_two_packages()
    volume = fdt.DTBVolume.from_packages([first, second])

    result_second = volume.query(1, '/box', 'bravo')
    result_first = volume.query(0, '/box', 'alpha')

    assert result_second.property.name == 'bravo'
    assert result_first.property.name == 'alpha'
    assert result_first.fdt.entries == [{'address': 4096, 'size': 256}]

    # export each package and reopen it through the ordinary offset-zero entry
    reopened_first = fdt.parse_dtb(result_first.fdt.to_dtb())
    reopened_second = fdt.parse_dtb(result_second.fdt.to_dtb())
    assert reopened_first.get_property('alpha', '/box').value == 11
    assert reopened_second.get_property('bravo', '/box').value == 22
    assert reopened_first.entries == [{'address': 4096, 'size': 256}]
    assert reopened_second.entries == [{'address': 8192, 'size': 256}]


def test_different_strings_table_relative_position():
    first, _ = make_two_packages()
    other_tree = fdt.FDT()
    other_tree.entries = [{'address': 16384, 'size': 256}]
    box = fdt.Node('box')
    box.append(fdt.PropWords('charlie', 33))
    box.append(fdt.PropWords('delta', 44))
    other_tree.root.append(box)
    other_blob = other_tree.to_dtb(version=17)

    assert fdt.Header.parse(other_blob).off_dt_strings != \
        fdt.Header.parse(first).off_dt_strings

    volume = fdt.DTBVolume.from_packages([first, other_blob])
    result = volume.query(1, '/box', 'charlie')
    assert result.property.value == 33
    assert result.fdt.get_property('delta', '/box').value == 44
    assert result.reserve_entries == [{'address': 16384, 'size': 256}]
    assert volume.query(0, '/box', 'alpha').property.value == 11


def test_signed_range_can_be_sliced_or_bounded():
    first, second = make_two_packages()
    volume = fdt.DTBVolume.from_packages([first, second])
    entry = volume.manifest(1)

    # caller slices the signed physical range into bytes for the original API
    sliced = volume.data[entry.offset:entry.offset + entry.length]
    parsed_slice = fdt.parse_dtb(sliced)
    assert parsed_slice.get_property('bravo', '/box').value == 22

    # equivalent bounded read without copying
    parsed_bounded = fdt.parse_dtb(volume.data, entry.offset, entry.length)
    assert parsed_bounded.get_property('bravo', '/box').value == 22
    assert parsed_bounded.source_offset == entry.offset
    assert parsed_bounded.source_length == entry.length


def test_fixed_directory_with_padding_respects_boundaries():
    first, second = make_two_packages()
    padding = b'\x00' * 32
    data = padding + first + padding + second
    entries = [
        (len(padding), len(first)),
        (len(padding) + len(first) + len(padding), len(second)),
    ]
    volume = fdt.DTBVolume(data, entries)

    assert volume.query(0, '/box', 'alpha').property.value == 11
    assert volume.query(1, '/box', 'bravo').property.value == 22

    with pytest.raises(ValueError):
        fdt.parse_dtb(data, entries[0][0], entries[0][1] - 10)

    view = volume.package_view(0)
    with pytest.raises(ValueError):
        view.u32(len(first))


def test_fdt_instances_do_not_share_reserve_lists():
    first, second = make_two_packages()
    volume = fdt.DTBVolume.from_packages([first, second])
    parsed_first = volume.open_package(0)
    parsed_second = volume.open_package(1)
    parsed_first.entries.append({'address': 99999, 'size': 1})
    assert parsed_second.entries == [{'address': 8192, 'size': 256}]
    plain = fdt.FDT()
    plain.entries.append({'address': 1, 'size': 1})
    assert fdt.FDT().entries == []


def build_shared_strings_package():
    tree = fdt.FDT()
    tree.entries = [{'address': 4096, 'size': 256}]
    node_a = fdt.Node('a')
    node_a.append(fdt.PropWords('shared', 1))
    node_b = fdt.Node('b')
    node_b.append(fdt.PropWords('shared', 2))
    tree.root.append(node_a)
    tree.root.append(node_b)
    return tree.to_dtb(version=17)


def test_correction_moves_following_package_and_keeps_strings():
    first = build_shared_strings_package()
    second = fdt.build_package('bravo', 22, 8192)
    directory = fdt.MutableDirectory([first, second])

    original_directory = directory.directory
    saved_second = directory.package_bytes(1)
    saved_view = directory.package_view(1)
    old_second_header = fdt.Header.parse(saved_second)

    receipt = directory.correct(0, '/a', 'shared', 'shared-renamed-long')

    # receipt carries the old package index and both directory positions
    assert receipt.package_index == 0
    assert receipt.old_position == original_directory[0]
    assert receipt.new_position == directory.directory[0]
    assert receipt.old_position != receipt.new_position

    corrected = directory.open_package(0)
    assert corrected.get_node('/a').props[0].name == 'shared-renamed-long'
    # the other property sharing the same strings offset keeps its real name
    assert corrected.get_node('/b').props[0].name == 'shared'
    assert corrected.get_node('/b').props[0].value == 2

    # the following package physically moved but still resolves correctly
    new_directory = directory.directory
    assert new_directory[1]['offset'] != original_directory[1]['offset']
    delayed = directory.query(1, '/box', 'bravo')
    assert delayed.property.name == 'bravo'
    assert delayed.property.value == 22
    assert delayed.reserve_entries == [{'address': 8192, 'size': 256}]

    # saved bytes and view of package two were not borrowed/mutated
    assert len(saved_second) == old_second_header.total_size
    assert saved_view.u32(0) == fdt.Header.MAGIC_NUMBER
    assert fdt.parse_dtb(saved_second).get_property('bravo', '/box').value == 22


def test_correction_receipt_rollback_restores_everything():
    first = build_shared_strings_package()
    second = fdt.build_package('bravo', 22, 8192)
    directory = fdt.MutableDirectory([first, second])
    original_directory = directory.directory

    receipt = directory.correct(0, '/a', 'shared', 'shared-renamed-long')
    # holders of the corrected signed blob can still read the long name
    corrected_standalone = fdt.parse_dtb(receipt.new_blob)
    assert corrected_standalone.get_node('/a').props[0].name == 'shared-renamed-long'

    directory.rollback_receipt(receipt)

    assert directory.directory == original_directory
    restored = directory.open_package(0)
    assert restored.get_node('/a').props[0].name == 'shared'
    assert restored.get_node('/a').props[0].value == 1
    assert restored.get_node('/b').props[0].name == 'shared'
    assert directory.query(1, '/box', 'bravo').property.value == 22

    # rolling back again must fail: no correction is currently applied
    with pytest.raises(ValueError):
        directory.rollback_receipt(receipt)


def test_receipt_cannot_modify_a_different_property():
    first = build_shared_strings_package()
    directory = fdt.MutableDirectory([first])
    receipt = directory.correct(0, '/a', 'shared', 'shared-renamed-long')
    directory.rollback_receipt(receipt)

    # a brand new property must not be touched by the old receipt
    other = fdt.MutableDirectory([fdt.build_package('alpha', 11, 4096)])
    with pytest.raises(ValueError):
        other.apply_receipt(receipt)
    assert other.query(0, '/box', 'alpha').property.value == 11

    # applying the receipt is only valid in the original-name state
    directory.apply_receipt(receipt)
    assert directory.open_package(0).get_node('/a').props[0].name == 'shared-renamed-long'
    with pytest.raises(ValueError):
        directory.apply_receipt(receipt)


def test_successive_corrections_are_supported():
    blob = fdt.build_package('alpha', 11, 4096)
    directory = fdt.MutableDirectory([blob])
    first_receipt = directory.correct(0, '/box', 'alpha', 'alpha-longer')
    second_receipt = directory.correct(0, '/box', 'alpha-longer', 'alpha-even-longer-name')

    current = directory.open_package(0)
    assert current.get_node('/box').props[0].name == 'alpha-even-longer-name'
    assert current.entries == [{'address': 4096, 'size': 256}]

    directory.rollback_receipt(second_receipt)
    assert directory.open_package(0).get_node('/box').props[0].name == 'alpha-longer'
    directory.rollback_receipt(first_receipt)
    restored = directory.open_package(0)
    assert restored.get_node('/box').props[0].name == 'alpha'
    assert restored.get_node('/box').props[0].value == 11
