# frozen_string_literal: true

module Zip
  module Package
    # Acceptance helper: runs both receiving machines against a written
    # package and reports, for each required lookup, the hit's local-header
    # offset and the card that record belongs to.
    class Acceptance
      attr_reader :package

      def initialize(package)
        @package = package.kind_of?(PackageFile) ? package : PackageFile.new(package)
      end

      # +selection+ supplies the card/name choice used for :self lookups.
      # Returns one hash per lookup requirement, in catalog order.
      def report(catalog, selection = nil)
        by_offset = card_keys_by_offset(selection)
        catalog.lookups.map do |lookup|
          name = lookup_name(lookup, selection)
          hit = lookup.a? ? @package.a_lookup(name) : @package.b_lookup(name)
          {
            machine: lookup.machine,
            name: name,
            expected_card_key: lookup.card_key,
            hit_card_key: hit ? by_offset[hit.local_offset] : nil,
            local_offset: hit&.local_offset,
            content: hit&.content
          }
        end
      end

      # True when every hit lands on its required card.
      def self.satisfied?(report)
        report.all? { |result| result[:hit_card_key] == result[:expected_card_key] }
      end

      private

      def card_keys_by_offset(selection)
        return {} unless selection

        selection.assignments.each_with_index.to_h do |assignment, index|
          [@package.local_records[index].offset, assignment.key]
        end
      end

      def lookup_name(lookup, selection)
        return lookup.name unless lookup.self_name?
        raise InvalidLookupError, 'Acceptance needs a selection for :self lookups' unless selection

        assignment = selection.by_key.fetch(lookup.card_key)
        lookup.a? ? assignment.primary_name : assignment.b_path
      end
    end

  end
end
