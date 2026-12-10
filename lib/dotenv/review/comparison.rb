module Dotenv
  module Review
    # Compares the indexes of two revisions of a `.env` text.
    #
    # Every key is classified as either a business value change (the
    # resolved value differs, was added or was removed — including values
    # that only changed because a variable they reference changed) or a
    # source boundary change (the resolved value is identical and only the
    # original byte ranges moved). Each change carries the earliest byte
    # position it affects in the new revision.
    class Comparison
      Change = Data.define(:key, :kind, :old_value, :new_value, :old_ranges, :new_ranges, :earliest_position)

      attr_reader :old_index, :new_index, :changes

      def initialize(old_index, new_index)
        @old_index = old_index
        @new_index = new_index
        @changes = compute_changes
      end

      def value_changes
        changes.select { |change| change.kind == :value }
      end

      def source_boundary_changes
        changes.select { |change| change.kind == :source_boundary }
      end

      def changed?
        !changes.empty?
      end

      # Earliest byte position in the new revision affected by any change.
      def earliest_position
        changes.map(&:earliest_position).compact.min
      end

      private

      def compute_changes
        (old_index.keys | new_index.keys).filter_map do |key|
          old_assignments = old_index.assignments_for(key)
          new_assignments = new_index.assignments_for(key)
          old_value = old_index[key]
          new_value = new_index[key]

          kind =
            if old_assignments.empty? || new_assignments.empty? || old_value != new_value
              :value
            elsif source_ranges(old_assignments) != source_ranges(new_assignments)
              :source_boundary
            end
          next unless kind

          Change.new(
            key: key,
            kind: kind,
            old_value: old_value,
            new_value: new_value,
            old_ranges: source_ranges(old_assignments),
            new_ranges: source_ranges(new_assignments),
            earliest_position: earliest(new_assignments, old_assignments)
          )
        end
      end

      def source_ranges(assignments)
        assignments.map { |assignment| [assignment.range, assignment.value_range, assignment.content_range] }
      end

      def earliest(new_assignments, old_assignments)
        relevant = new_assignments.any? ? new_assignments : old_assignments
        relevant.map { |assignment| assignment.range.begin }.min
      end
    end
  end
end
