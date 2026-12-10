module Geocoder
  module Survey
    # Why a round of explanations cannot jointly hold. A witness names the
    # actual road segments (recomputed origin coordinate pairs under each
    # device) and the original receipts that conflict.
    class Witness
      attr_reader :receipts, :core_receipt_ids, :retained_loop, :reasons

      def initialize(receipts:, core_receipt_ids:, retained_loop:, reasons:)
        @receipts = receipts
        @core_receipt_ids = core_receipt_ids
        @retained_loop = retained_loop
        @reasons = reasons
      end

      def core_receipts
        @receipts.select { |receipt| @core_receipt_ids.include?(receipt.id) }
      end

      def to_h
        {
          :core_receipt_ids => @core_receipt_ids.sort,
          :closed_loop_retained => @retained_loop,
          :reasons => @reasons,
          :receipts => @receipts.map { |receipt|
            {
              :receipt => receipt.id,
              :journal => receipt.journal_id,
              :segment => [receipt.from_place, receipt.to_place],
              :recorded_octant => receipt.octant,
              :recorded_back_octant => receipt.back_octant
            }
          }
        }
      end
    end
  end
end
