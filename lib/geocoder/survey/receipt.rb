module Geocoder
  module Survey
    # A receipt ("回单") left by a survey leg. The only directional record is
    # an eight-way compass point; some receipts additionally register a
    # backward look ("回望") over the same pair of points.
    class Receipt
      attr_reader :id, :journal_id, :sequence, :from_place, :to_place,
                  :octant, :back_octant, :recorded_on, :note

      def initialize(id:, journal_id:, sequence:, from_place:, to_place:,
                     octant:, back_octant: nil, recorded_on: nil, note: nil)
        unless OCTANTS.include?(octant)
          raise SurveyError,
            "receipt #{id} bears #{octant.inspect}, expected one of #{OCTANTS.inspect}"
        end
        if back_octant && !OCTANTS.include?(back_octant)
          raise SurveyError,
            "receipt #{id} back-look bears #{back_octant.inspect}, expected one of #{OCTANTS.inspect}"
        end
        @id = id.to_s
        @journal_id = journal_id.to_s
        @sequence = sequence.to_i
        @from_place = from_place.to_s
        @to_place = to_place.to_s
        @octant = octant
        @back_octant = back_octant
        @recorded_on = recorded_on
        @note = note
      end

      def looks_back?
        !back_octant.nil?
      end

      # Place pairs this receipt makes claims about.
      def pairs
        looks_back? ? [[from_place, to_place], [to_place, from_place]] :
                      [[from_place, to_place]]
      end

      def to_s
        "#{id}:#{from_place}->#{to_place}=#{octant}" \
          "#{back_octant ? "(back #{back_octant})" : ""}"
      end
    end
  end
end
