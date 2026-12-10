# coding: US-ASCII
# frozen_string_literal: true
require "test/unit"
require "base64"

class TestArchive < Test::Unit::TestCase
  def test_old_reader_layout_and_partial_tail
    archive = Base64::Archive.new("TUVO\nUk8=\n")
    assert_equal Base64.decode64("TUVO\nUk8=\n"), archive.read_old

    archive = Base64::Archive.new("TWF")
    assert_equal "Ma", archive.read_old

    archive = Base64::Archive.new("TW E")
    assert_equal "Ma", archive.read_old

    archive = Base64::Archive.new("T W E")
    assert_equal "Ma", archive.read_old
  end

  def test_new_reader_transmission_has_no_folds
    archive = Base64::Archive.new("TWFu\nTWFu\n")
    assert_equal "TWFuTWFu", archive.transmission
    assert_equal "ManMan", archive.read_new
    assert_equal "ManMan", archive.read_old
    assert_predicate archive, :consistent?
  end

  def test_new_reader_rejects_unpadded_or_folded_tail
    archive = Base64::Archive.new("TWE")
    assert_equal "Ma", archive.read_old
    assert_raise(ArgumentError) { archive.read_new }
    assert_not_predicate archive, :consistent?

    archive = Base64::Archive.new("TWE\n")
    assert_not_predicate archive, :consistent?
  end

  def test_sign_records_reader_range_and_confirmed_bytes
    archive = Base64::Archive.new("TWFu TWFu")
    signature = archive.sign(0...4, reader: :old)
    assert_equal 0...4, signature.range
    assert_equal :old, signature.reader
    assert_equal "Man", signature.bytes
    assert archive.verify(signature.id)

    signature = archive.sign(5...9, reader: :new)
    assert_equal "Man", signature.bytes
    assert archive.verify(signature.id)
  end

  def test_new_reader_fragment_with_whitespace_cannot_be_confirmed
    archive = Base64::Archive.new("TWFu TWFu")
    assert_raise(ArgumentError) { archive.sign(0...5, reader: :new) }

    signature = archive.sign(0...5, reader: :new, bytes: "signed last month")
    assert_false archive.verify(signature.id)
    assert_nil archive.readback(signature.id)
  end

  def test_correction_changes_fewest_permitted_positions
    archive = Base64::Archive.new("TWFu")
    receipt = archive.correct({1 => "e"}, permits: [0, 1, 2, 3])
    assert_equal "TWVu", archive.text
    assert_equal "Men", archive.read_old
    assert_equal [2], receipt.changes.map(&:position)
    change = receipt.changes.first
    assert_equal 1, change.round
    assert_equal "F", change.from
    assert_equal "V", change.to
    assert_equal [], receipt.affected_signatures
    assert_equal "TWFu", archive.source
  end

  def test_correction_keeps_unaffected_signatures
    archive = Base64::Archive.new("TWFuTWFu")
    first = archive.sign(0...4, reader: :new)

    receipt = archive.correct({4 => "e"}, permits: (0..7).to_a)
    assert_equal "TWFuTWVu", archive.text
    assert_equal [6], receipt.changes.map(&:position)
    assert_equal [], receipt.affected_signatures
    assert archive.verify(first.id)
  end

  def test_correction_reports_signature_it_would_break
    archive = Base64::Archive.new("TWFuTWFu")
    signature = archive.sign(4...8, reader: :new)

    assert_nil archive.correct({3 => "Z"}, permits: (0..7).to_a)
    conflict = archive.conflict
    assert_include conflict.signatures, signature.id
    assert_equal "TWFuTWFu", archive.text
    assert archive.verify(signature.id)

    receipt = archive.correct({3 => "Z"}, permits: (0..7).to_a, revoke: [signature.id])
    assert_equal "TWFuWmFu", archive.text
    assert_equal [signature.id], receipt.revoked
    assert_false archive.verify(signature.id)
  end

  def test_correction_restores_broken_signed_fragment
    archive = Base64::Archive.new("TWFu")
    old_signed = archive.sign(0...4, reader: :old, bytes: "Men")
    new_signed = archive.sign(0...4, reader: :new, bytes: "Men")
    assert_false archive.verify(old_signed.id)
    assert_false archive.verify(new_signed.id)

    receipt = archive.correct({}, permits: [2])
    assert_equal "TWVu", archive.text
    assert_equal [2], receipt.changes.map(&:position)
    assert archive.verify(old_signed.id)
    assert archive.verify(new_signed.id)
  end

  def test_overlapping_signatures_with_clashing_reads_conflict
    archive = Base64::Archive.new("TWFuTWFu")
    first = archive.sign(0...4, reader: :new)
    second = archive.sign(2...6, reader: :new, bytes: "XX")

    assert archive.verify(first.id)
    assert_false archive.verify(second.id)

    assert_nil archive.correct({0 => "M"}, permits: (0..7).to_a)
    conflict = archive.conflict
    assert_include conflict.signatures, first.id
    assert_include conflict.signatures, second.id
    difference = conflict.differences.find { |d| d.signature_id == second.id }
    assert_equal "XX", difference.expected
    assert_equal Base64.strict_decode64("FuTW"), difference.actual
    assert_equal 0, difference.offset
  end

  def test_unpermitted_positions_conflict_and_leave_volume_queryable
    archive = Base64::Archive.new("TWFu")
    assert_nil archive.correct({0 => "Z"}, permits: [2, 3])
    conflict = archive.conflict
    assert_equal [0, 1], conflict.positions.sort
    assert_equal "TWFu", archive.text
    assert_equal "TWFu", archive.source
    assert_equal "Man", archive.read_old
  end

  def test_unsatisfiable_old_reader_signature_reports_exact_difference
    archive = Base64::Archive.new("TWFu")
    signature = archive.sign(0...4, reader: :old, bytes: "Mane")
    assert_nil archive.correct({}, permits: [0, 1, 2, 3])
    conflict = archive.conflict
    assert_equal [signature.id], conflict.signatures
    difference = conflict.differences.first
    assert_equal "Mane", difference.expected
    assert_equal "Man", difference.actual
    assert_equal 3, difference.offset
  end

  def test_fold_permission_completes_tail_padding
    archive = Base64::Archive.new("TWE \n")
    receipt = archive.correct({}, permits: [3, 4])
    assert_equal [], receipt.changes
    assert_not_predicate archive, :consistent?

    archive = Base64::Archive.new("TWE \n")
    receipt = archive.correct({}, permits: [3, 4], fold: true)
    assert_equal "TWE=\n", archive.text
    assert_equal [3], receipt.changes.map(&:position)
    assert_predicate archive, :consistent?
    assert_equal "Ma", archive.read_new
    assert_equal "Ma", archive.read_old
  end

  def test_fold_completion_needs_permitted_positions
    archive = Base64::Archive.new("TWE \n")
    receipt = archive.correct({}, permits: [4], fold: true)
    assert_equal [], receipt.changes
    assert_not_predicate archive, :consistent?
  end

  def test_publish_requires_both_readers_to_agree
    archive = Base64::Archive.new("TWE")
    assert_raise(Base64::Archive::Error) { archive.publish }

    archive = Base64::Archive.new("TWFu\nTWFu\n")
    version = archive.publish
    assert_equal 1, version.id
    assert_equal "ManMan", version.read_old
    assert_equal "ManMan", version.read_new
  end

  def test_published_versions_reopen_independently
    archive = Base64::Archive.new("TWFuTWFu")
    first = archive.sign(0...4, reader: :new)
    second = archive.sign(4...8, reader: :new)
    version = archive.publish
    assert_equal [first.id, second.id].sort, version.signatures.map(&:id).sort

    archive.correct({3 => "Z"}, permits: (0..7).to_a, revoke: [second.id])
    assert_equal "ManZan", archive.read_old

    reopened = archive.open(version.id)
    assert_equal "ManMan", reopened.read_old
    assert_equal "Man", reopened.read_old(0...4)
    assert reopened.verify(second.id)
    assert_equal "Man", reopened.signature(second.id).bytes
    assert_equal "ManZan", archive.read_old
  end

  def test_receipts_trace_changes_back_to_original_positions
    archive = Base64::Archive.new("TWFuTWFu")
    archive.correct({1 => "e"}, permits: (0..7).to_a)
    archive.correct({1 => "o"}, permits: (0..7).to_a)

    assert_equal 2, archive.receipts.length
    assert_equal [1, 2], archive.receipts.map(&:round)
    assert_equal [2, 2], archive.receipts.map { |r| r.changes.first.position }

    changes = archive.changes_at(2)
    assert_equal [1, 2], changes.map(&:round)
    assert_equal %w[F V], changes.map(&:from)
    assert_equal %w[V 9], changes.map(&:to)

    assert_equal [1, 2], archive.impact(2...3).map(&:round)
    assert_equal [], archive.impact(0...2)
    assert_equal "MonMan", archive.read_old
  end

  def test_impact_of_signature
    archive = Base64::Archive.new("TWE \n")
    signature = archive.sign(0...5, reader: :old)
    assert_equal [], archive.impact_of(signature.id)

    receipt = archive.correct({}, permits: [3, 4], fold: true)
    assert_equal [signature.id], receipt.affected_signatures
    assert_equal [receipt.round], archive.impact_of(signature.id).map(&:round)
    assert archive.verify(signature.id)
  end

  def test_ticket_expectations_are_checked
    archive = Base64::Archive.new("TWFu")
    signature = archive.sign(0...4, reader: :old)
    assert_raise(ArgumentError) do
      archive.correct({}, permits: [], expect: {signature.id => "wrong"})
    end
    receipt = archive.correct({}, permits: [], expect: {signature.id => "Man"})
    assert_equal [], receipt.changes
  end

  def test_invalid_arguments
    archive = Base64::Archive.new("TWFu")
    assert_raise(ArgumentError) { archive.sign(0...99) }
    assert_raise(ArgumentError) { archive.sign(0...4, reader: :weird) }
    assert_raise(ArgumentError) { archive.correct({9 => "x"}, permits: [0]) }
    assert_raise(ArgumentError) { archive.correct({0 => "x"}, permits: [99]) }
    assert_raise(ArgumentError) { archive.correct({0 => "ab", 1 => "xy"}, permits: [0]) }
    assert_raise(ArgumentError) { archive.correct({}, permits: [], revoke: [123]) }
    assert_raise(ArgumentError) { archive.open(1) }
  end

  def test_large_volume_with_thousands_of_fragments
    data = (0...24000).map { |i| (i * 37 + 11) % 256 }.pack("C*")
    source = Base64.encode64(data)
    archive = Base64::Archive.new(source)

    ids = []
    position = 0
    while position + 8 <= 24000
      ids << archive.sign(position...(position + 8), reader: :old).id
      position += 8
    end
    assert_operator ids.length, :>=, 2500

    decoded = Base64.decode64(source)

    # A correction in the unsigned tail affects no signature.
    tail_offset = decoded.bytesize - 10
    receipt = archive.correct({tail_offset => "Q"}, permits: (0...source.length).to_a)
    assert_equal [], receipt.affected_signatures
    assert_operator receipt.changes.length, :<=, 4
    assert_equal "Q", archive.read_old.byteslice(tail_offset, 1)

    # Repeated corrections at the same place stay auditable per receipt.
    target = archive.signature(ids[100])
    offset_in_target = nil
    target.range.each do |physical|
      next if source[physical] == "\n"
      content_index = source[0...physical].delete(" \t\r\n").length
      if content_index % 4 == 0
        offset_in_target = content_index / 4 * 3
        break
      end
    end
    2.times do |round|
      value = ("R".ord + round).chr
      receipt = archive.correct({offset_in_target => value},
                                permits: (0...source.length).to_a,
                                revoke: round.zero? ? [target.id] : [])
      assert_equal value, archive.read_old.byteslice(offset_in_target, 1)
      assert_equal round + 2, receipt.round
    end
    assert_equal 2, archive.impact(target.range).length

    # Every signature not revoked still reads its confirmed bytes.
    (ids - [target.id]).each { |id| assert archive.verify(id), "signature #{id} broke" }

    # Publishing keeps the signed scope of that moment; later rounds do not
    # invalidate the published volume.
    version = archive.publish
    another = archive.signature(ids[200])
    archive.correct({}, permits: [], revoke: [another.id])
    assert_include version.signatures.map(&:id), another.id
    assert_not_include archive.valid_signatures.map(&:id), another.id
    assert version.verify(another.id)
    assert_predicate archive.open(version.id), :consistent?
  end

  def test_version_receipts_are_frozen_at_publish
    archive = Base64::Archive.new("TWFu")
    archive.correct({1 => "e"}, permits: (0..3).to_a)
    version = archive.publish
    assert_equal 1, version.receipts.length
    archive.correct({1 => "i"}, permits: (0..3).to_a)
    assert_equal 1, version.receipts.length
    assert_equal 2, archive.receipts.length
  end
end
