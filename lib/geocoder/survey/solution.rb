module Geocoder
  module Survey
    # One trip-wide story that jointly holds: a single device calibration and
    # one chosen leg explanation per receipt, with every chosen registration
    # of a place sharing that place's displayed coordinates.
    class Solution
      attr_reader :device, :choices

      def initialize(device, choices = {})
        @device = device
        @choices = choices
      end

      def add(receipt, explanation)
        @choices[receipt.id] = explanation
      end

      def receipt_ids
        @choices.keys
      end

      def explanation_for(receipt_id)
        @choices[receipt_id.to_s]
      end

      # Origins used for a place. A solution only stays valid while they all
      # display at the exact same coordinate.
      def origins_for(place_id)
        @choices.values.flat_map { |explanation|
          [explanation.from_origin, explanation.to_origin]
        }.select { |origin| origin.place_id == place_id.to_s }.uniq
      end

      def display_coordinates_for(place_id)
        origins_for(place_id).map(&:coordinates).uniq
      end

      def display_consistent?
        @choices.values.flat_map { |explanation|
          [explanation.from_origin, explanation.to_origin]
        }.group_by(&:place_id).all? do |_place_id, origins|
          origins.map(&:coordinates).uniq.size == 1
        end
      end

      def complete?(receipts)
        receipts.all? { |receipt| @choices.key?(receipt.id) } &&
          @choices.values.all?(&:matches?) &&
          display_consistent?
      end

      def identity
        [device.id, @choices.map { |receipt_id, explanation|
          [receipt_id, explanation.from_origin.id, explanation.to_origin.id]
        }.sort]
      end

      def ==(other)
        other.is_a?(Solution) && other.identity == identity
      end
      alias eql? ==

      def hash
        identity.hash
      end

      def to_h
        {
          :device => device.id,
          :calibration => device.calibration,
          :legs => @choices.keys.sort.map { |receipt_id|
            @choices[receipt_id].to_h.merge(:receipt => receipt_id)
          },
          :display_origins => display_origins_h
        }
      end

      private

      def display_origins_h
        @choices.values.flat_map { |explanation|
          [explanation.from_origin, explanation.to_origin]
        }.uniq.group_by(&:place_id).transform_values { |origins|
          {
            :coordinates => origins.first.coordinates,
            :origin_ids => origins.map(&:id).sort,
            :sources => origins.map(&:source).compact.uniq
          }
        }
      end
    end
  end
end
