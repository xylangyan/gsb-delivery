module Geocoder
  module Survey
    # An origin registration ("原登记"): one candidate source for a displayed
    # chart coordinate. Several registrations may share the same display
    # coordinates while pointing at different geographic sources.
    class Origin
      attr_reader :id, :place_id, :coordinates, :device, :source

      def initialize(id:, place_id:, coordinates:, device:, source: nil)
        @id = id.to_s
        @place_id = place_id.to_s
        @coordinates = normalize(coordinates)
        @device = device
        @source = source
      end

      # Recompute the bearing to another registration under this origin's
      # device calibration, proving the receipt can be replayed locally.
      def bearing_to(other)
        device.bearing(self, other)
      end

      def octant_to(other)
        device.octant(self, other)
      end

      def ==(other)
        other.is_a?(Origin) && other.id == id
      end
      alias eql? ==

      def hash
        id.hash
      end

      def to_s
        "#{id}@#{place_id}#{coordinates.inspect}/#{device}"
      end

      private

      def normalize(coordinates)
        unless coordinates.is_a?(Array) && coordinates.size == 2 &&
               coordinates.all? { |c| c.is_a?(Numeric) }
          raise SurveyError,
            "origin #{id} needs [lat, lon] numeric coordinates, got #{coordinates.inspect}"
        end
        coordinates.map(&:to_f)
      end
    end
  end
end
