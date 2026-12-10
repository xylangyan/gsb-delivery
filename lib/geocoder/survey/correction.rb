module Geocoder
  module Survey
    # A later, small place correction ("地点更正"). It registers a new origin
    # for one place and only affects the receipts of a short segment. Old
    # registrations are never deleted, so every pre-correction explanation
    # remains checkable.
    class Correction
      attr_reader :id, :place_id, :origin_id, :coordinates, :device_id,
                  :source, :affected_receipt_ids

      def initialize(id:, place_id:, origin_id:, coordinates:, device_id:,
                     source: nil, affected_receipt_ids: [])
        @id = id.to_s
        @place_id = place_id.to_s
        @origin_id = origin_id.to_s
        @coordinates = coordinates.map(&:to_f)
        @device_id = device_id.to_s
        @source = source
        @affected_receipt_ids = affected_receipt_ids.map(&:to_s)
      end

      def affects?(receipt)
        @affected_receipt_ids.empty? ||
          @affected_receipt_ids.include?(receipt.id.to_s)
      end

      def to_h
        {
          :id => @id,
          :place_id => @place_id,
          :origin_id => @origin_id,
          :coordinates => @coordinates,
          :device_id => @device_id,
          :source => @source,
          :affected_receipt_ids => @affected_receipt_ids
        }
      end
    end
  end
end
