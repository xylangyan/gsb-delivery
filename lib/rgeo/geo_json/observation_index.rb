# frozen_string_literal: true

require_relative "json_io"
require_relative "feature_stream"

module RGeo
  module GeoJSON
    # Streams the elements of a JSON array without materializing the whole
    # document. The input may be an Array, a Hash containing observations or
    # rows, JSON text, a path, an IO, or a CSV table.
    class JsonArrayStream
      ELEMENT_KEYS = %w[observations rows].freeze

      def initialize(input)
        @input = input
      end

      def each_element
        return enum_for(:each_element) unless block_given?

        case @input
        when nil
          nil
        when Array
          @input.each { |element| yield element }
        when Delivery::ObservationTable
          @input.rows.each { |element| yield element }
        when Hash
          array = Delivery.fetch_any(@input, ELEMENT_KEYS) || []
          array.each { |element| yield element } if array.is_a?(Array)
        when String
          if path?(@input)
            File.open(@input, "rb") { |io| scan(io) { |element| yield element } }
          elsif csv?(@input)
            scan_csv(@input) { |element| yield element }
          else
            scan(StringIO.new(@input)) { |element| yield element }
          end
        else
          if @input.respond_to?(:read)
            scan(@input) { |element| yield element }
          else
            raise RGeo::Error::ParseError, "Unsupported observation table: #{@input.class}"
          end
        end
        self
      end

      private

      def path?(value)
        return false if value.include?("\n")
        return false if value.lstrip.start_with?("[", "{")

        File.file?(value)
      end

      def csv?(value)
        first = value.each_line.first.to_s
        first.include?(",") && !first.lstrip.start_with?("[", "{")
      end

      def scan(io)
        reader = FeatureStream::CharReader.new(io)
        reader.skip_ws
        first = reader.peek
        if first == 91 # top-level array
          reader.getc
          each_array_element(reader) { |element| yield element }
        elsif first == 123 # object containing the array
          reader.getc
          loop do
            reader.skip_ws
            byte = reader.peek
            break if byte.nil? || byte == 125

            if byte == 44
              reader.getc
              next
            end
            raw_key = reader.read_value_raw
            key = JsonIO.parse(raw_key)
            reader.skip_ws
            reader.getc if reader.peek == 58
            reader.skip_ws
            if ELEMENT_KEYS.include?(key.to_s) && reader.peek == 91
              reader.getc
              each_array_element(reader) { |element| yield element }
              break
            else
              reader.read_value_raw
            end
          end
        end
      end

      def each_array_element(reader)
        loop do
          reader.compact
          reader.skip_ws
          byte = reader.peek
          break if byte.nil? || byte == 93

          if byte == 44
            reader.getc
            next
          end
          raw = reader.read_value_raw
          yield JsonIO.parse(raw)
        end
        reader.getc if reader.peek == 93
      end

      def scan_csv(text)
        lines = text.each_line
        headers = nil
        lines.each do |line|
          line = line.strip
          next if line.empty?

          values = line.split(",").map(&:strip)
          if headers.nil?
            headers = values
            next
          end
          row = {}
          headers.each_with_index { |header, index| row[header] = values[index] }
          yield row
        end
      end
    end

    # Compact, streamed index of accepted companion observations. Each
    # accepted observation is keyed only by source, direction, source record
    # id, member index, and vertex index; coordinates are never part of the
    # key, and identical keys are rejected rather than merged.
    class ObservationIndex
      SEPARATOR = "\u001F"

      attr_reader :size, :capacity

      def initialize(capacity: nil)
        @capacity = capacity
        @capacity = Integer(@capacity) unless @capacity.nil?
        @entries = {}
        @record_directions = {}
        @size = 0
        @matched = 0
        @overflow = []
      end
      # Builds an index from an observation table. Rows from a source other
      # than the signed source are excluded; rows with an unknown direction
      # are rejected.
      def self.from(input, manifest = nil)
        manifest = Delivery.coerce_manifest(manifest)
        index = new(capacity: capacity_for(input, manifest))
        JsonArrayStream.new(input).each_element do |row|
          observation = row.is_a?(Delivery::Observation) ? row : Delivery::Observation.from_hash(
            row,
            default_source: manifest&.source,
            default_direction: manifest&.direction
          )
          index.add(observation, manifest)
        end
        index.finish!
        index
      end

      def self.capacity_for(input, manifest)
        if input.is_a?(Delivery::ObservationTable)
          return input.capacity || manifest&.capacity
        end
        if input.is_a?(Hash)
          explicit = Delivery.fetch_any(input, %w[capacity observation_capacity])
          return explicit unless explicit.nil?
        end

        manifest&.capacity
      end

      def add(observation, manifest = nil)
        return unless source_matches?(observation, manifest)

        unless %i[forward reverse].include?(observation.direction)
          raise Delivery::InvalidObservation,
                "Observation #{observation.record_id} has an unrecognised reading " \
                "direction #{observation.direction.inspect}"
        end

        key = key_for(
          observation.source,
          observation.direction,
          observation.record_id,
          observation.member_index,
          observation.vertex_index
        )
        if @entries.key?(key)
          raise Delivery::Mismatch.new(
            "Duplicate observation for source record #{observation.record_id} " \
            "(source #{observation.source.inspect}, direction #{observation.direction}, " \
            "member #{observation.member_index}, vertex #{observation.vertex_index})",
            record_ids: [observation.record_id]
          )
        end

        @entries[key] = observation.meters
        @size += 1
        record_key = "#{observation.source}#{SEPARATOR}#{observation.record_id}"
        directions = (@record_directions[record_key] ||= [])
        directions << observation.direction unless directions.include?(observation.direction)
        @overflow << observation.record_id if @capacity && @size > @capacity
      end

      def finish!
        if @capacity && @size > @capacity
          raise Delivery::CapacityExceeded.new(
            "Companion observation table holds #{@size} observations " \
            "but the manifest permits #{@capacity}",
            record_ids: @overflow
          )
        end
        self
      end

      # Raises for any observation that never resolved to a member/vertex.
      def finish_unresolved!
        return if @entries.empty?

        raise Delivery::Mismatch.new(
          "Companion observations do not resolve to a delivered member/vertex",
          record_ids: unresolved_record_ids
        )
      end

      def meters(source, direction, record_id, member_index, vertex_index)
        @entries[key_for(source, direction, record_id, member_index, vertex_index)]
      end

      # Returns the metres for the key and removes it from the index, so that
      # keys left behind are exactly the observations that never resolved.
      def take(source, direction, record_id, member_index, vertex_index)
        key = key_for(source, direction, record_id, member_index, vertex_index)
        return nil unless @entries.key?(key)

        meters = @entries.delete(key)
        @matched += 1
        meters
      end

      # Readings declared for a source record, or nil when it has none.
      def directions_for(source, record_id)
        @record_directions["#{source}#{SEPARATOR}#{record_id}"]
      end

      def matched
        @matched
      end

      # Record ids for observations that never resolved to a member/vertex.
      def unresolved_record_ids
        @entries.each_key.map { |key| key.split(SEPARATOR, 4)[2] }.uniq
      end

      def key?(source, direction, record_id, member_index, vertex_index)
        @entries.key?(key_for(source, direction, record_id, member_index, vertex_index))
      end

      def empty?
        @entries.empty?
      end

      private

      def source_matches?(observation, manifest)
        return true if manifest.nil? || manifest.source.nil?
        return true if observation.source.nil?

        observation.source.to_s == manifest.source
      end

      def key_for(source, direction, record_id, member_index, vertex_index)
        [source, direction, record_id, member_index, vertex_index].join(SEPARATOR)
      end
    end
  end
end
