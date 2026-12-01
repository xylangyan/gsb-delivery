require 'rspec'
require File.expand_path(File.join(File.dirname(__FILE__), '..', 'lib', 'diffy'))

describe Diffy::RecordDiff do
  def span(id, start_line, end_line)
    { :id => id, :start_line => start_line, :end_line => end_line }
  end

  # Two consecutive material records that both contain an identical
  # "已复核" line.  The first record loses a preceding line, the second record
  # is untouched.  A third record's final line loses its trailing newline.
  let(:left_text) do
    "M1头部\n删除我\n已复核\nM2头部\n已复核\nM3头部\n描述三\n"
  end
  let(:right_text) do
    "M1头部\n已复核\nM2头部\n已复核\nM3头部\n描述三"
  end
  let(:left_records) do
    [span('R1', 1, 3), span('R2', 4, 5), span('R3', 6, 7)]
  end
  let(:right_records) do
    [span('R1', 1, 2), span('R2', 3, 4), span('R3', 5, 6)]
  end
  let(:record_diff) do
    Diffy::RecordDiff.new(
      left_text, right_text,
      :left_records => left_records,
      :right_records => right_records
    )
  end

  describe '#changes' do
    it 'reports only records that genuinely changed' do
      expect(record_diff.changes.map(&:id)).to eq(%w(R1 R3))
    end

    it 'does not report the untouched record whose hunk context repeats text' do
      expect(record_diff.changes.map(&:id)).not_to include('R2')
    end

    it 'is enumerable and yields the same changes' do
      expect(record_diff.map(&:id)).to eq(%w(R1 R3))
    end

    it 'returns changes in document order' do
      ids = record_diff.changes.map do |change|
        change.left_record&.start_line || change.right_record.start_line
      end
      expect(ids).to eq(ids.sort)
    end
  end

  describe 'a record with a deleted line' do
    let(:change) { record_diff.changes.find { |c| c.id == 'R1' } }

    it 'points at the matching record span on both sides' do
      expect(change.left_record.range).to eq(1..3)
      expect(change.right_record.range).to eq(1..2)
    end

    it 'names the removed physical line on the left only' do
      expect(change.left_changed_lines).to eq([2])
      expect(change.right_changed_lines).to eq([])
    end

    it 'keeps the underlying physical diff line for review' do
      expect(change.physical_lines).to eq(["-删除我\n"])
    end

    it 'does not flag a missing newline' do
      expect(change.left_missing_newline).to eq(false)
      expect(change.right_missing_newline).to eq(false)
    end
  end

  describe 'a record whose last line has no trailing newline' do
    let(:change) { record_diff.changes.find { |c| c.id == 'R3' } }

    it 'keeps the physical change even though the visible text matches' do
      expect(change.left_changed_lines).to eq([7])
      expect(change.right_changed_lines).to eq([6])
    end

    it 'flags the missing newline only on the right side' do
      expect(change.left_missing_newline).to eq(false)
      expect(change.right_missing_newline).to eq(true)
    end

    it 'retains the no-newline marker among the physical lines' do
      expect(change.physical_lines).to eq(
        [
          "-描述三\n",
          "+描述三\n",
          "\\ No newline at end of file\n"
        ]
      )
    end

    it 'is considered changed solely because of the newline difference' do
      identical = Diffy::RecordDiff.new(
        "描述三\n", "描述三",
        :left_records => [span('R', 1, 1)],
        :right_records => [span('R', 1, 1)]
      )
      expect(identical.changes.map(&:id)).to eq(['R'])
    end
  end

  describe 'identity' do
    it 'matches records by id, not by repeated description text' do
      duplicate = "已复核\n已复核\n"
      diff = Diffy::RecordDiff.new(
        duplicate, duplicate,
        :left_records => [span('A', 1, 1), span('B', 2, 2)],
        :right_records => [span('A', 1, 1), span('B', 2, 2)]
      )
      expect(diff.changes).to be_empty
    end

    it 'keeps a left-only record as a deletion' do
      diff = Diffy::RecordDiff.new(
        "keep\ngone\n", "keep\n",
        :left_records => [span('A', 1, 1), span('B', 2, 2)],
        :right_records => [span('A', 1, 1)]
      )
      change = diff.changes.first
      expect(change.id).to eq('B')
      expect(change.right_record).to be_nil
      expect(change.left_changed_lines).to eq([2])
      expect(change.right_changed_lines).to eq([])
    end

    it 'keeps a right-only record as an addition' do
      diff = Diffy::RecordDiff.new(
        "keep\n", "keep\nadded\n",
        :left_records => [span('A', 1, 1)],
        :right_records => [span('A', 1, 1), span('B', 2, 2)]
      )
      change = diff.changes.first
      expect(change.id).to eq('B')
      expect(change.left_record).to be_nil
      expect(change.left_changed_lines).to eq([])
      expect(change.right_changed_lines).to eq([2])
    end
  end

  describe 'multi-line material descriptions' do
    it 'attributes several changed lines to a single record' do
      left = "head\nold1\nold2\ntail\n"
      right = "head\nnew1\nnew2\ntail\n"
      records = [span('R', 1, 4)]
      diff = Diffy::RecordDiff.new(
        left, right,
        :left_records => records,
        :right_records => records
      )
      change = diff.changes.first
      expect(change.left_changed_lines).to eq([2, 3])
      expect(change.right_changed_lines).to eq([2, 3])
      expect(change.physical_lines).to eq(
        ["-old1\n", "-old2\n", "+new1\n", "+new2\n"]
      )
    end
  end

  describe 'a missing newline on the left side' do
    it 'flags the left side and keeps the marker' do
      diff = Diffy::RecordDiff.new(
        "a\nb", "a\nb\n",
        :left_records => [span('R', 1, 2)],
        :right_records => [span('R', 1, 2)]
      )
      change = diff.changes.first
      expect(change.left_missing_newline).to eq(true)
      expect(change.right_missing_newline).to eq(false)
      expect(change.physical_lines).to include(
        "\\ No newline at end of file\n"
      )
    end
  end

  describe 'a missing newline on both sides' do
    it 'keeps both markers and flags both sides' do
      diff = Diffy::RecordDiff.new(
        "a\nb", "a\nB",
        :left_records => [span('R', 1, 2)],
        :right_records => [span('R', 1, 2)]
      )
      change = diff.changes.first
      expect(change.left_missing_newline).to eq(true)
      expect(change.right_missing_newline).to eq(true)
      expect(change.physical_lines.count { |l| l.start_with?('\\') }).to eq(2)
    end
  end

  describe 'with no differences' do
    it 'reports no changes' do
      diff = Diffy::RecordDiff.new(
        "a\nb\n", "a\nb\n",
        :left_records => [span('R', 1, 2)],
        :right_records => [span('R', 1, 2)]
      )
      expect(diff.changes).to be_empty
    end
  end

  describe 'with several hunks' do
    it 'attributes each hunk to its own record' do
      left = "a1\nb1\nc1\nd1\n"
      right = "a1\nB1\nc1\nD1\n"
      records = [span('R1', 1, 2), span('R2', 3, 4)]
      diff = Diffy::RecordDiff.new(
        left, right,
        :left_records => records,
        :right_records => records,
        :diff => '-U0'
      )
      expect(diff.changes.map(&:id)).to eq(%w(R1 R2))
      r1 = diff.changes.find { |c| c.id == 'R1' }
      r2 = diff.changes.find { |c| c.id == 'R2' }
      expect(r1.left_changed_lines).to eq([2])
      expect(r2.left_changed_lines).to eq([4])
    end
  end

  describe 'span objects' do
    it 'accepts objects responding to id, start_line and end_line' do
      record = Struct.new(:id, :start_line, :end_line)
      diff = Diffy::RecordDiff.new(
        "a\nx\n", "a\ny\n",
        :left_records => [record.new('R', 1, 2)],
        :right_records => [record.new('R', 1, 2)]
      )
      expect(diff.changes.first.id).to eq('R')
    end
  end

  describe '#physical_diff' do
    it 'exposes the ordinary Diffy::Diff for low-level line review' do
      expect(record_diff.physical_diff).to be_a(Diffy::Diff)
    end

    it 'keeps the plain line output in the original text format' do
      expect(record_diff.physical_diff.to_s(:text)).to eq(
        <<-DIFF
 M1头部
-删除我
 已复核
 M2头部
 已复核
 M3头部
-描述三
+描述三
\\ No newline at end of file
        DIFF
      )
    end
  end
end
