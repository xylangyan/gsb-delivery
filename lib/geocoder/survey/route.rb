module Geocoder
  module Survey
    # The whole trip as an ordered sequence of receipts, possibly spanning
    # several daily journals and revisiting places.
    class Route
      attr_reader :id, :journal_ids

      def initialize(id:, legs:)
        @id = id.to_s
        @legs = legs.sort_by { |leg| [leg[:journal_id].to_s, leg[:sequence].to_i] }
        @journal_ids = @legs.map { |leg| leg[:journal_id].to_s }.uniq
      end

      def legs
        @legs.dup
      end

      # Ordered list of [from_place, to_place] pairs the trip traverses.
      def pairs
        @legs.map { |leg| [leg[:from_place].to_s, leg[:to_place].to_s] }
      end

      def place_ids
        pairs.flatten.uniq
      end

      # True when the route returns to a place it visited earlier
      # ("重回前一地点").
      def revisits?
        seen = {}
        pairs.each do |from_place, to_place|
          return true if seen.key?(to_place)
          seen[from_place] = true
          seen[to_place] = true
        end
        false
      end

      # A closed loop ("闭环"): the route ends where it began.
      def closed_loop?
        return false if @legs.empty?
        pairs.first.first == pairs.last.last
      end

      def to_s
        "#{id}(#{@legs.size} legs, #{journal_ids.size} journals)"
      end
    end
  end
end
