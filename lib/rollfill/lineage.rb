# frozen_string_literal: true

module Rollfill
  # Click-through lineage of one row: the first original measurement (or the
  # order that manufactured the seed zero) and every fill order the value
  # actually passed through.
  class Lineage
    attr_reader :row, :cell, :writes

    def self.report(materializer, row)
      new(row, materializer.cell(row), materializer.history[row].dup)
    end

    def initialize(row, cell, writes)
      @row = row
      @cell = cell
      @writes = writes
    end

    def missing?
      cell.nil?
    end

    # The ultimate evidence: an original measurement row, or the fill order
    # that manufactured the zero when no supply value existed.
    def root
      return nil if missing?

      if cell.origin.observation?
        {kind: Origin::OBSERVATION, row: cell.origin.row}
      else
        {kind: Origin::SYNTHETIC_ZERO,
         order_id: cell.origin.order_id,
         row: cell.origin.row}
      end
    end

    # Fill orders that actually wrote/passed this cell, in execution order.
    def fill_chain
      cell ? cell.chain : []
    end

    def first_write
      writes.first
    end

    def to_h
      return {row: row, status: :missing, writes: writes.map(&:to_h)} if
        missing?

      {
        row: row,
        status: :filled,
        value: cell.value,
        root: root,
        writer: cell.writer&.to_h,
        fill_chain: fill_chain,
        writes: writes.map(&:to_h)
      }
    end
  end

  # One row whose value or provenance differs between two materializations.
  Change = Struct.new(:row, :before_cell, :after_cell, :kind) do
    def to_h
      {
        row: row,
        kind: kind.to_s,
        before: before_cell&.to_h,
        after: after_cell&.to_h
      }
    end
  end

  # Diff two materializations (two versions of the ledger) over a selected
  # original-row range. Same value with a different source is reported as
  # +provenance_changed+, not silently ignored.
  class Diff
    def self.between(before_mat, after_mat, row_range)
      new(before_mat, after_mat).over(row_range)
    end

    def initialize(before_mat, after_mat)
      @before_mat = before_mat
      @after_mat = after_mat
    end

    def over(row_range)
      row_range.map do |row|
        before_cell = @before_mat.cell(row)
        after_cell = @after_mat.cell(row)
        classify(row, before_cell, after_cell)
      end.compact
    end

    def classify(row, before_cell, after_cell)
      return nil if same?(before_cell, after_cell)

      kind = if before_cell.nil?
               :filled
             elsif after_cell.nil?
               :cleared
             elsif before_cell.value != after_cell.value
               :value_changed
             else
               :provenance_changed
             end
      Change.new(row, before_cell, after_cell, kind)
    end

    def same?(before_cell, after_cell)
      before_cell == after_cell
    end
  end
end
