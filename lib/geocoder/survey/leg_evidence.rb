module Geocoder
  module Survey
    # One evaluated (device, origin pair) combination for a receipt.
    class LegExplanation
      attr_reader :device, :from_origin, :to_origin, :bearing, :octant,
                  :back_bearing, :back_octant, :receipt, :mismatches

      def initialize(device:, from_origin:, to_origin:, bearing:, octant:,
                     back_bearing:, back_octant:)
        @device = device
        @from_origin = from_origin
        @to_origin = to_origin
        @bearing = bearing
        @octant = octant
        @back_bearing = back_bearing
        @back_octant = back_octant
        @receipt = nil
        @mismatches = []
      end

      def bind(receipt)
        @receipt = receipt
        @mismatches = []
        if octant != receipt.octant
          @mismatches << [:octant, receipt.octant, octant]
        end
        if receipt.looks_back? && back_octant != receipt.back_octant
          @mismatches << [:back_octant, receipt.back_octant, back_octant]
        end
        self
      end

      def matches?
        @mismatches.empty?
      end

      def key
        [device.id, from_origin.id, to_origin.id]
      end

      def to_h
        {
          :receipt => receipt&.id,
          :device => device.id,
          :calibration => device.calibration,
          :from_origin => from_origin.id,
          :to_origin => to_origin.id,
          :from_coordinates => from_origin.coordinates,
          :to_coordinates => to_origin.coordinates,
          :source => to_origin.source,
          :bearing => bearing.round(4),
          :octant => octant,
          :back_bearing => back_bearing.round(4),
          :back_octant => back_octant,
          :matches => matches?
        }
      end
    end
  end
end
