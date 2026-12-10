module Geocoder
  module Survey
    # A daily journal ("日卷"): receipts recorded on one leg of the trip, in
    # sequence. Each journal is individually explainable but explanations that
    # work journal by journal need not combine into one trip-wide story.
    class Journal
      attr_reader :id, :date, :receipts

      def initialize(id:, date: nil, receipts: [])
        @id = id.to_s
        @date = date
        @receipts = receipts.sort_by(&:sequence)
        @receipts.each { |r| tag(r) }
      end

      def add(receipt)
        tag(receipt)
        @receipts = (@receipts + [receipt]).sort_by(&:sequence)
        receipt
      end

      def place_ids
        @receipts.flat_map { |r| [r.from_place, r.to_place] }.uniq
      end

      def pairs
        @receipts.flat_map(&:pairs).uniq
      end

      def find_receipt(id)
        @receipts.find { |r| r.id == id.to_s }
      end

      def to_s
        "#{id}(#{date || "undated"}, #{receipts.size} receipts)"
      end

      private

      def tag(receipt)
        unless receipt.journal_id == @id
          raise SurveyError,
            "receipt #{receipt.id} belongs to journal #{receipt.journal_id}, not #{@id}"
        end
      end
    end
  end
end
