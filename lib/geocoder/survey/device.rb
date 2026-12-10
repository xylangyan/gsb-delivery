module Geocoder
  module Survey
    # A device generation. Different generations reduce the same pair of
    # points with different bearing calibrations, so a receipt is only
    # reproducible under the device that originally recorded it.
    class Device
      CALIBRATIONS = [:linear, :spherical].freeze

      attr_reader :id, :calibration

      def initialize(id, calibration)
        unless CALIBRATIONS.include?(calibration)
          raise UnknownDeviceError,
            "unknown device calibration #{calibration.inspect} " \
            "(expected one of #{CALIBRATIONS.map(&:inspect).join(', ')})"
        end
        @id = id.to_s
        @calibration = calibration
      end

      # Degrees clockwise from north, reduced by this device's calibration.
      def bearing(from, to)
        Geocoder::Calculations.bearing_between(
          from.coordinates, to.coordinates, :method => calibration
        )
      end

      # Eight-way compass point the device would print for the given pair.
      def octant(from, to)
        Geocoder::Calculations.compass_point(bearing(from, to))
      end

      def ==(other)
        other.is_a?(Device) && other.id == id && other.calibration == calibration
      end
      alias eql? ==

      def hash
        [id, calibration].hash
      end

      def to_s
        "#{id}(#{calibration})"
      end
    end
  end
end
