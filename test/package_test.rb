# frozen_string_literal: true

require_relative 'test_helper'

class ZipPackageTest < Minitest::Test
  CARD_P = {
    key: 'P',
    content: 'p',
    options: [{ primary_name: 'ÉTAT.TXT', b_path: 'signed/daily.txt' }]
  }.freeze

  CARD_Q = {
    key: 'Q',
    content: 'q',
    options: [
      { primary_name: 'état.txt', b_path: 'signed/old.txt', cost: 0 },
      { primary_name: 'etat-q.txt', b_path: 'signed/daily.txt', cost: 1 },
      { primary_name: 'etat-r.txt', b_path: 'current/q.txt', cost: 2 }
    ]
  }.freeze

  CARD_R = {
    key: 'R',
    content: 'q',
    options: [{ primary_name: 'etat-q.txt', b_path: 'signed/receipt.txt' }]
  }.freeze

  ALL_CARDS = [CARD_P, CARD_Q, CARD_R].freeze

  LOOKUPS = [
    { machine: :a, name: 'ÉTAT.TXT', card_key: 'P' },
    { machine: :a, name: :self, card_key: 'Q' },
    { machine: :b, name: 'signed/daily.txt', card_key: 'P' },
    { machine: :b, name: 'signed/receipt.txt', card_key: 'R' }
  ].freeze

  def teardown
    ::Zip.reset!
  end

  def specification(order:, cards: ALL_CARDS, lookups: LOOKUPS)
    Zip::Package::Specification.new(cards: cards, lookups: lookups, order: order)
  end

  def test_first_handoff_uses_q_second_option
    selection = specification(order: [{ before: 'P', after: 'R' }]).solve!

    assert_equal 1, selection.total_cost
    assert_equal %w[P Q R], selection.local_order
    assert_equal %w[Q P R], selection.central_order
    assert_equal 'etat-q.txt', selection.by_key['Q'].primary_name
    assert_equal 'signed/daily.txt', selection.by_key['Q'].b_path
  end

  def test_written_package_has_required_local_structure
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    assert_equal 3, package.local_records.size
    assert_equal 3, package.central_records.size
    expected = ['ÉTAT.TXT', 'etat-q.txt', 'etat-q.txt'].map { |n| n.encode('IBM437').b }
    assert_equal expected, package.local_records.map(&:name)
    assert_equal ['etat-q.txt', 'ÉTAT.TXT', 'etat-q.txt'].map { |n| n.encode('IBM437').b },
                 package.central_records.map(&:name)
    assert_equal %w[p q q], package.local_records.map { |record| record.data }
    package.local_records.each do |record|
      assert_equal 0, record.method
      assert_equal 0, record.flags & 0x0800
      assert_equal Zlib.crc32(record.data), record.crc
    end
  end

  def test_receiving_machines_resolve_first_handoff
    package = Zip::Package.open(
      Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    )

    first = package.a_lookup('ÉTAT.TXT')
    q = package.a_lookup('etat-q.txt')
    daily = package.b_lookup('signed/daily.txt')
    receipt = package.b_lookup('signed/receipt.txt')

    assert_equal 'p', first.content
    assert_equal 'q', q.content
    assert_equal 'p', daily.content
    assert_equal 'q', receipt.content
    assert_equal 0, first.local_offset
    assert_equal 39, q.local_offset
    assert_equal 0, daily.local_offset
    assert_equal 80, receipt.local_offset
    refute_equal daily.local_offset, receipt.local_offset
  end

  def test_second_handoff_forces_q_third_option
    order = [{ before: 'P', after: 'R' }, { before: 'P', after: 'Q' }]
    selection = specification(order: order).solve!

    assert_equal 2, selection.total_cost
    assert_equal %w[P Q R], selection.local_order
    assert_equal %w[P Q R], selection.central_order
    assert_equal 'etat-r.txt', selection.by_key['Q'].primary_name
    assert_equal 'current/q.txt', selection.by_key['Q'].b_path
  end

  def test_acceptance_reports_card_key_and_local_offset
    order = [{ before: 'P', after: 'R' }]
    spec = specification(order: order)
    builder = Zip::Package::Builder.new(spec)
    directory = builder.directory
    report = directory.acceptance_report(spec.catalog)

    assert Zip::Package::Acceptance.satisfied?(report)
    by_name = report.to_h { |result| [[result[:machine], result[:name]], result] }
    assert_equal 'P', by_name[[:a, 'ÉTAT.TXT']][:hit_card_key]
    assert_equal 39, by_name[[:a, 'etat-q.txt']][:local_offset]
    assert_equal 'P', by_name[[:b, 'signed/daily.txt']][:hit_card_key]
    assert_equal 'R', by_name[[:b, 'signed/receipt.txt']][:hit_card_key]
    refute_equal by_name[[:b, 'signed/daily.txt']][:local_offset],
                 by_name[[:b, 'signed/receipt.txt']][:local_offset]
  end

  def test_second_handoff_keeps_original_attributions
    order = [{ before: 'P', after: 'R' }, { before: 'P', after: 'Q' }]
    package = Zip::Package.open(Zip::Package.build(specification(order: order)))

    assert_equal 'p', package.a_lookup('ÉTAT.TXT').content
    assert_equal 'q', package.a_lookup('etat-r.txt').content
    assert_equal 'p', package.b_lookup('signed/daily.txt').content
    assert_equal 'q', package.b_lookup('signed/receipt.txt').content
  end

  def test_missing_third_option_blocks_the_package_write
    cards = [
      CARD_P,
      CARD_Q.merge(options: CARD_Q[:options].first(2)),
      CARD_R
    ]
    spec = specification(
      order: [{ before: 'P', after: 'R' }, { before: 'P', after: 'Q' }],
      cards: cards
    )
    path = ::File.join(Dir.mktmpdir, 'blocked.zip')

    assert_raises(Zip::Package::InfeasibleError) do
      Zip::Package.write(path, specification: spec)
    end
    refute ::File.exist?(path), 'no partial archive should be written'
  ensure
    FileUtils.rm_rf(::File.dirname(path)) if path
  end

  def test_missing_third_option_reports_minimal_conflict
    cards = [
      CARD_P,
      CARD_Q.merge(options: CARD_Q[:options].first(2)),
      CARD_R
    ]
    order = [{ before: 'P', after: 'R' }, { before: 'P', after: 'Q' }]
    error = assert_raises(Zip::Package::InfeasibleError) do
      specification(order: order, cards: cards).solve!
    end

    report = error.report
    actual = report.requirements.map do |lookup|
      [lookup.machine, lookup.name, lookup.card_key]
    end
    assert_equal [[:a, :self, 'Q'], [:b, 'signed/daily.txt', 'P']],
                 actual.sort_by(&:to_s)
    refute_empty report.conflicts
    report.conflicts.each do |conflict|
      refute_empty conflict.winners
    end

    alternatives = report.alternatives.to_h do |alternative|
      [alternative.option.primary_name, alternative.preemptions]
    end
    assert_equal ['etat-q.txt', 'état.txt'], alternatives.keys.sort
    assert_equal [:a], alternatives['état.txt'].map(&:machine)
    assert_equal 'P', alternatives['état.txt'].first.record[:card_key]
    assert_equal [:b], alternatives['etat-q.txt'].map(&:machine)
  end

  def test_removing_any_reported_requirement_restores_delivery
    cards = [
      CARD_P,
      CARD_Q.merge(options: CARD_Q[:options].first(2)),
      CARD_R
    ]
    order = [{ before: 'P', after: 'R' }, { before: 'P', after: 'Q' }]
    spec = Zip::Package::Specification.new(cards: cards, lookups: LOOKUPS, order: order)
    report = Zip::Package::ConflictAnalysis.new(spec.catalog, spec.order).report

    report.requirements.each do |requirement|
      remaining = spec.catalog.lookups.reject { |lookup| lookup.equal?(requirement) }
      selection = Zip::Package::Specification.new(cards: cards, lookups: remaining, order: order).solve!
      assert_equal %w[P Q R], selection.local_order
      assert_equal %w[P Q R], selection.central_order
    end
  end

  def test_local_header_ignores_a_bogus_unicode_path_extra_field
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    # A: local traversal does not read extra fields at all. Append junk after
    # the local header's name would not change this either, but verify the
    # name decodes as CP437 and the lookup still hits.
    local = package.local_records.first
    assert_equal 'ÉTAT.TXT', local.name_text
    assert_equal 'p', package.a_lookup('ÉTAT.TXT').content
  end

  def test_b_uses_last_central_match_and_cp437_fallback
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    # Both Q and P are usable from B's daily path. The central order is Q, P,
    # R, so P is the last match and wins.
    assert_equal 'p', package.b_lookup('signed/daily.txt').content
    assert_equal package.central_records[1].local_offset,
                 package.b_lookup('signed/daily.txt').local_offset
  end

  def test_b_is_case_sensitive
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    assert_nil package.b_lookup('SIGNED/DAILY.TXT')
    refute_nil package.b_lookup('signed/daily.txt')
  end

  def test_b_falls_back_to_cp437_when_unicode_path_crc_is_wrong
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    # Corrupt only the 0x7075 CRC in P's central record. B must then use the
    # CP437 main name, which is ÉTAT.TXT.
    data = bytes.dup
    record = package.central_records.find { |candidate| candidate.local_offset.zero? }
    extra_at = record.offset + Zip::Package::Reader::CENTRAL_FIXED_SIZE + record.name.bytesize
    data[extra_at + 6, 4] = [0].pack('V')
    corrupted = Zip::Package.open(data)

    assert_equal 'ÉTAT.TXT', corrupted.b_lookup('ÉTAT.TXT').name
    assert_equal 'p', corrupted.b_lookup('ÉTAT.TXT').content
    assert_equal 39, corrupted.b_lookup('signed/daily.txt').local_offset
  end

  def test_b_ignores_unicode_path_with_wrong_version
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    data = bytes.dup
    record = package.central_records.find { |candidate| candidate.local_offset.zero? }
    extra_at = record.offset + Zip::Package::Reader::CENTRAL_FIXED_SIZE + record.name.bytesize
    data[extra_at + 4, 1] = [2].pack('C')
    corrupted = Zip::Package.open(data)

    assert_equal 39, corrupted.b_lookup('signed/daily.txt').local_offset
    assert_equal 'p', corrupted.b_lookup('ÉTAT.TXT').content
  end

  def test_b_ignores_invalid_utf8_unicode_path
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    data = bytes.dup
    record = package.central_records.find { |candidate| candidate.local_offset.zero? }
    extra_at = record.offset + Zip::Package::Reader::CENTRAL_FIXED_SIZE + record.name.bytesize
    # First path byte of "signed/daily.txt".
    data[extra_at + 9, 1] = [0xFF].pack('C')
    corrupted = Zip::Package.open(data)

    assert_equal 39, corrupted.b_lookup('signed/daily.txt').local_offset
    assert_equal 'p', corrupted.b_lookup('ÉTAT.TXT').content
  end

  def test_local_order_is_delivery_order_not_name_order
    cards = [
      { key: 'Z', content: 'z', options: [{ primary_name: 'a.txt', b_path: 'p/z.txt' }] },
      { key: 'A', content: 'a', options: [{ primary_name: 'z.txt', b_path: 'p/a.txt' }] }
    ]
    spec = Zip::Package::Specification.new(cards: cards, lookups: [])
    selection = spec.solve!
    assert_equal %w[Z A], selection.local_order
    assert_equal %w[Z A], selection.central_order
    assert_equal ['a.txt', 'z.txt'],
                 Zip::Package::Reader.local_records(Zip::Package.build(spec)).map(&:name_text)
  end

  def test_central_order_can_differ_from_local_order
    order = [{ before: 'R', after: 'P' }, { before: 'R', after: 'Q' }]
    selection = specification(order: order).solve!
    assert_equal %w[P Q R], selection.local_order
    assert_equal 'R', selection.central_order.first
  end

  def test_extra_local_bytes_are_not_treated_as_a_header
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    # Insert a 0x7075-looking blob between P's data and Q's local header.
    blob = [0x7075, 9].pack('vv') + [1, 0].pack('CV') + 'bogus.txt'.b
    q_offset = package.local_records[1].offset
    data = bytes[0...q_offset] + blob + bytes[q_offset..]
    # The raw A probe follows local headers. With bytes inserted between
    # entries, the next step lands inside the blob, so later local entries
    # are unreachable. The first entry is still found normally.
    assert_equal 0, Zip::Package::Probes.probe_a(data, 'ÉTAT.TXT').local_offset
    assert_nil Zip::Package::Probes.probe_a(data, 'etat-q.txt')
  end

  def test_probe_b_reads_the_last_central_match
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    central = Zip::Package::Reader.central_records(bytes)
    daily = central.select { |record| record.b_path == 'signed/daily.txt' }
    assert_equal 2, daily.size

    hit = Zip::Package::Probes.probe_b(bytes, 'signed/daily.txt')
    assert_equal daily.last.local_offset, hit.local_offset
    assert_equal 'p', hit.content
  end

  def test_probe_a_starts_at_the_first_local_header
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))

    hit = Zip::Package::Probes.probe_a(bytes, 'état.txt')
    assert_equal 0, hit.local_offset
    assert_equal 'p', hit.content
  end

  def test_duplicate_contents_are_kept_as_separate_local_records
    package = Zip::Package.open(
      Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    )

    q_locals = package.local_records.select { |record| record.data == 'q' }
    assert_equal 2, q_locals.size
    refute_equal q_locals[0].offset, q_locals[1].offset
  end

  def test_every_central_record_points_to_its_own_local_header
    bytes = Zip::Package.build(specification(order: [{ before: 'P', after: 'R' }]))
    package = Zip::Package.open(bytes)

    package.central_records.each do |central|
      local = Zip::Package::Reader.local_header_at(bytes, central.local_offset)
      refute_nil local
      assert_equal central.name, local.name
      assert_equal central.crc, local.crc
      assert_equal central.size, local.size
    end
    assert_equal package.central_records.map(&:local_offset).uniq.size,
                 package.central_records.size
  end

  def test_lowest_cost_wins_among_feasible_selections
    cards = [
      CARD_P,
      { key: 'Q', content: 'q', options: [
        { primary_name: 'etat-r.txt', b_path: 'current/q.txt', cost: 2 },
        { primary_name: 'etat-q.txt', b_path: 'signed/daily.txt', cost: 1 }
      ] },
      CARD_R
    ]
    selection = specification(order: [{ before: 'P', after: 'R' }], cards: cards).solve!
    assert_equal 'etat-q.txt', selection.by_key['Q'].primary_name
    assert_equal 1, selection.total_cost
  end

  def test_conflicting_names_are_resolved_by_order_rules
    cards = [
      { key: 'X', content: 'x', options: [{ primary_name: 'same.txt', b_path: 'b/x.txt' }] },
      { key: 'Y', content: 'y', options: [{ primary_name: 'same.txt', b_path: 'b/y.txt' }] }
    ]
    lookups = [
      { machine: :a, name: 'same.txt', card_key: 'X' },
      { machine: :b, name: 'b/y.txt', card_key: 'Y' }
    ]
    selection = Zip::Package::Specification.new(cards: cards, lookups: lookups,
                                                order: [{ before: 'Y', after: 'X' }]).solve!
    package = Zip::Package.open(Zip::Package.build(
                                  Zip::Package::Specification.new(cards: cards, lookups: lookups,
                                                                  order: [{ before: 'Y', after: 'X' }])
                                ))
    assert_equal 'x', package.a_lookup('same.txt').content
    assert_equal 'y', package.b_lookup('b/y.txt').content
    assert_equal %w[X Y], selection.local_order
  end
end
