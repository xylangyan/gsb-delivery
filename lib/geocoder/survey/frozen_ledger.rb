module Geocoder
  module Survey
    # A frozen ledger of historical results produced by large independent
    # route rolls ("大卷"). When a leg is covered here the audit must not
    # reduce its bearing again: the recorded octant stands as the historical
    # result, while reopened receipts may still be recomputed under their own
    # device calibration.
    class FrozenLedger
      def initialize(entries = [])
        @entries = {}
        entries.each { |entry| add(entry) }
      end

      # An entry keys a place pair to the octant confirmed historically.
      def add(entry)
        key = pair_key(entry.fetch(:from_place), entry.fetch(:to_place))
        @entries[key] = entry.dup.freeze
      end

      def frozen?(from_place, to_place)
        @entries.key?(pair_key(from_place, to_place))
      end

      def lookup(from_place, to_place)
        @entries.fetch(pair_key(from_place, to_place)) do
          raise MissingLedgerEntryError,
            "no frozen result for #{from_place}->#{to_place}"
        end
      end

      def entries
        @entries.values.dup
      end

      def size
        @entries.size
      end

      private

      def pair_key(from_place, to_place)
        [from_place.to_s, to_place.to_s]
      end
    end
  end
end
