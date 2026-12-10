module Geocoder
  module Survey
    # Holds every origin registration and answers the two questions the
    # inventory cares about: which registrations back a displayed place, and
    # which of them share identical display coordinates.
    class OriginRegistry
      def initialize(origins = [])
        @by_id = {}
        @by_place = {}
        origins.each { |origin| add(origin) }
      end

      def add(origin)
        if @by_id.key?(origin.id)
          raise SurveyError, "duplicate origin registration #{origin.id}"
        end
        @by_id[origin.id] = origin
        (@by_place[origin.place_id] ||= []) << origin
        origin
      end

      def [](id)
        @by_id.fetch(id.to_s) do
          raise UnknownOriginError, "no origin registration #{id.inspect}"
        end
      end

      def for_place(place_id)
        @by_place.fetch(place_id.to_s) do
          raise UnknownPlaceError, "no origin registration for place #{place_id.inspect}"
        end.dup
      end

      def places
        @by_place.keys
      end

      def all
        @by_id.values.dup
      end

      # Registrations sharing the exact same displayed [lat, lon].
      def display_groups
        @by_place.values.flatten.group_by { |origin|
          [origin.place_id, origin.coordinates]
        }.values.select { |group| group.size > 1 }
      end

      def size
        @by_id.size
      end
    end
  end
end
