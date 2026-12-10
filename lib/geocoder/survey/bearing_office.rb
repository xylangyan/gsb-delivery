module Geocoder
  module Survey
    # Recomputes bearings locally from origin registrations. This is the only
    # place that reduces a pair of points to an octant, so every explanation
    # in an audit can be replayed on this machine without contacting a service.
    class BearingOffice
      def initialize(devices:, origins:)
        @devices = devices
        @origins = origins
      end

      # Every (device, from-origin, to-origin) combination that reproduces
      # the receipt's octant (and its back-look, when registered).
      def explanations_for(receipt)
        from_candidates = origins_for(receipt.from_place)
        to_candidates = origins_for(receipt.to_place)

        @devices.each.flat_map do |device|
          from_candidates.flat_map do |from_origin|
            to_candidates.map do |to_origin|
              evaluate(receipt, device, from_origin, to_origin)
            end
          end
        end.select(&:matches?)
      end

      # Recompute a single, already chosen explanation. Used when a receipt is
      # reopened: the bearing and geographic source are re-reduced under the
      # exact same device calibration that confirmed them.
      def recompute(device, from_origin, to_origin)
        bearing = device.bearing(from_origin, to_origin)
        LegExplanation.new(
          device: device,
          from_origin: from_origin,
          to_origin: to_origin,
          bearing: bearing,
          octant: Geocoder::Calculations.compass_point(bearing),
          back_bearing: (bearing + 180.0) % 360.0,
          back_octant: Geocoder::Calculations.compass_point((bearing + 180.0) % 360.0)
        )
      end

      # All evaluations, including failures, so an audit can quote the actual
      # road segments and receipts that break an attempted explanation.
      def evaluations_for(receipt)
        @devices.each.flat_map do |device|
          origins_for(receipt.from_place).flat_map do |from_origin|
            origins_for(receipt.to_place).map do |to_origin|
              evaluate(receipt, device, from_origin, to_origin)
            end
          end
        end
      end

      private

      def evaluate(receipt, device, from_origin, to_origin)
        explanation = recompute(device, from_origin, to_origin)
        explanation.bind(receipt)
        explanation
      end

      def origins_for(place_id)
        @origins.for_place(place_id)
      end
    end
  end
end
