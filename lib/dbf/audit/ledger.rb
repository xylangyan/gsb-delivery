# frozen_string_literal: true

require 'set'

module DBF
  module Audit
    # One physical original item. The same physical item may be recopied into
    # another roll under a different row; copies sharing an item number are one
    # item, and duplicate copies inside one paper manifest are counted once.
    Item = Data.define(:item_number, :units, :source)

    # A paper manifest slip: at one shift, +manifest+ is either an Integer
    # piece count or a Set naming the exact original items on the slip.
    # +result+ is :pass for a pass manifest and :fail for one recording
    # explicit failures.
    PaperSlip = Data.define(:shift, :gate, :manifest, :result, :source) do
      def named?
        manifest.is_a?(Set)
      end

      def pass?
        result == :pass
      end

      def count
        named? ? manifest.size : manifest
      end

      def items
        named? ? manifest : nil
      end
    end

    # One DBF row as observed at a shift. +cells+ holds the uncast logical
    # state (:true, :false, or :blank) of each gate in gate order.
    ShiftEntry = Data.define(:shift, :item_number, :cells, :units) do
      def gate_state(gate)
        cells.fetch(gate)
      end
    end

    # A ledger joins the per-shift DBF readings, the paper slips, and the
    # re-inspection permissions granted between shifts. It never mutates the
    # recorded history: re-inspection only constrains what a later shift may
    # conclude, it never rewrites an earlier shift's recorded results or slips.
    class Ledger
      attr_reader :gates, :shifts, :permissions, :slips, :items

      # @param gates [Integer] number of inspection gates (logical columns)
      # @param shifts [Array] ordered shift labels, earliest first
      def initialize(gates:, shifts:)
        raise DBF::Error, 'a ledger needs at least one gate' if gates.to_i < 1
        raise DBF::Error, 'a ledger needs at least one shift' if shifts.empty?

        @gates = gates.to_i
        @shifts = shifts.map(&:to_sym)
        @entries = []
        @slips = []
        @permissions = Set.new
        @items = {}
        @provenance = Hash.new { |hash, key| hash[key] = [] }
      end

      def initialize_copy(other)
        super
        @entries = other.entries
        @slips = other.slips.dup
        @permissions = other.permissions.dup
        @items = other.items.dup
        @provenance = other.send(:provenance_hash).transform_values(&:dup)
      end

      # Register a physical item and its unit count plus where the original can
      # be checked, as +source:+ with :roll and :physical_row keys.
      def register_item(item_number, units, source: nil)
        @items[item_number] = Item.new(item_number, units, source)
        self
      end

      # Add a shift DBF reading from already-decoded logical states. A second
      # row for the same physical item (a recopy into another roll) counts
      # once; its cells must agree with the row already on file.
      def add_entry(shift:, item_number:, cells:, units: nil, source: nil)
        shift = shift.to_sym
        raise DBF::Error, "unknown shift #{shift}" unless @shifts.include?(shift)

        states = Array(cells)
        if states.size != @gates || states.any? { |state| ![:true, :false, :blank].include?(state) }
          raise DBF::Error, "cells must be #{@gates} values of :true, :false, or :blank"
        end

        existing = @entries.find { |entry| entry.shift == shift && entry.item_number == item_number }
        if existing
          if existing.cells != states
            raise DBF::Error, "recopied entry for #{item_number} at #{shift} disagrees with the original"
          end
        else
          @entries << ShiftEntry.new(shift, item_number, states, units)
        end

        track_provenance(item_number, shift, source)
        self
      end

      # Add a reading directly from a DBF table, keeping the original logical
      # bytes apart (a blank cell is not treated as a recorded failure). Unit
      # counts come from #register_item or #add_entry.
      def add_table_entry(table, shift:, item_number:, row:, source: nil)
        states = @gates.times.map { |gate| LogicalCell.read(table, row, gate) }
        location = source || {roll: table.name, physical_row: row}
        add_entry(shift:, item_number:, cells: states, source: location)
      end

      # +manifest+ carries either count: (piece total) or items: (exact list).
      def add_slip(shift:, gate:, result: :pass, source: nil, **manifest)
        paper = manifest[:items]&.to_set || manifest[:count]
        slip = PaperSlip.new(shift:, gate:, manifest: paper, result:, source:)
        raise DBF::Error, "unknown shift #{slip.shift}" unless @shifts.include?(slip.shift)
        raise DBF::Error, "unknown gate #{slip.gate}" unless slip.gate.between?(0, @gates - 1)
        unless [:pass, :fail].include?(slip.result)
          raise DBF::Error, 'slip result must be :pass or :fail'
        end
        raise DBF::Error, 'a slip needs a count or an item list' if slip.manifest.nil?

        @slips << slip
        self
      end

      # Grant permission to re-inspect +item_number+ at +gate+ during a later
      # shift. Without it, that gate's result must carry over from the prior
      # shift even when neither table recorded a conclusion.
      def permit_reinspection(item_number, gate)
        raise DBF::Error, "unknown gate #{gate}" unless gate.between?(0, @gates - 1)

        @permissions << [item_number, gate]
        self
      end

      def permitted?(item_number, gate)
        @permissions.include?([item_number, gate])
      end

      def entries(shift = nil)
        shift.nil? ? @entries.dup : @entries.select { |entry| entry.shift == shift.to_sym }
      end

      def item_numbers
        @entries.map(&:item_number).uniq
      end

      def units_of(item_number)
        entry = @entries.find { |row| row.item_number == item_number && !row.units.nil? }
        entry&.units || @items[item_number]&.units
      end

      # Every roll and physical row where an item can be traced, including
      # recopies into other rolls.
      def provenance(item_number)
        locations = provenance_hash[item_number].dup
        item = @items[item_number]
        locations << item.source if item&.source
        locations.uniq
      end

      def slips_for(shift, gate)
        @slips.select { |slip| slip.shift == shift.to_sym && slip.gate == gate }
      end

      def reconcile
        Reconciliation.new(self)
      end

      private

      def provenance_hash
        @provenance
      end

      def track_provenance(item_number, shift, source)
        return unless source

        @provenance[item_number] << source.merge(shift:)
      end
    end
  end
end
