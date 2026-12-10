# frozen_string_literal: true

require "stringio"

module RGeo
  module GeoJSON
    # Scans a GeoJSON FeatureCollection without first materializing the whole
    # document as a Hash. Features are yielded one at a time, in source order.
    #
    # The scanner understands nested objects and strings, so it is safe for
    # arbitrary GeoJSON coordinates and property values. For inputs that are
    # not FeatureCollections, the top-level members are captured and can be
    # reconstructed with #to_h.
    class FeatureStream
      def initialize(input, coder: nil)
        @input = input
        @coder = coder
        @metadata_raw = {}
        @features = []
        @saw_features = false
        @top_level_type = nil
        @collection = false
      end

      # The parsed values of top-level members other than "features".
      def metadata
        @metadata_raw.each_with_object({}) do |(key, raw), result|
          result[key] = JsonIO.parse(raw)
        end
      end

      # True when the input was a FeatureCollection (or had a features array).
      def feature_collection?
        @collection
      end

      # Features that were retained by the last scan. This is normally empty
      # because scanning streams features to the caller.
      def retained_features
        @features
      end

      # Reconstructs a Hash for inputs that were not FeatureCollections.
      def to_h
        metadata
      end

      # Yields each feature hash in source order. Returns an Enumerator when no
      # block is given.
      def each_feature(&block)
        return enum_for(:each_feature) unless block

        case @input
        when Feature
          @collection = false
          block.call(encode_feature(@input))
        when FeatureCollection
          @collection = true
          @input.each { |feature| block.call(encode_feature(feature)) }
        when Array
          @collection = true
          @input.each do |feature|
            if feature.is_a?(Feature)
              block.call(encode_feature(feature))
            elsif feature.is_a?(Hash) && feature["type"] == "Feature"
              block.call(feature)
            end
          end
        when Hash
          scan_hash(@input, &block)
        when String
          if path?(@input)
            File.open(@input, "rb") { |io| scan_text(io, &block) }
          else
            scan_text(StringIO.new(@input), &block)
          end
        else
          if @input.respond_to?(:read)
            scan_text(@input, &block)
          else
            raise RGeo::Error::ParseError, "Unsupported GeoJSON input: #{@input.class}"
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

      def encode_feature(feature)
        return @coder.encode(feature) if @coder

        geometry = feature.respond_to?(:geometry) ? feature.geometry : feature
        RGeo::GeoJSON.encode(
          RGeo::GeoJSON::Feature.new(
            geometry,
            feature.respond_to?(:feature_id) ? feature.feature_id : nil,
            feature.respond_to?(:properties) ? feature.properties : {}
          )
        )
      end

      def scan_hash(hash, &block)
        type = hash["type"]
        if type == "FeatureCollection" || hash["features"].is_a?(Array)
          @collection = true
          @metadata_raw["type"] = JsonIO.generate(type) unless type.nil?
          hash.each do |key, value|
            next if key == "features"

            @metadata_raw[key] = JsonIO.generate(value)
          end
          features = hash["features"]
          features = [] unless features.is_a?(Array)
          features.each do |feature|
            block.call(feature) if feature.is_a?(Hash) && feature["type"] == "Feature"
          end
        elsif type == "Feature"
          @collection = false
          hash.each { |key, value| @metadata_raw[key] = JsonIO.generate(value) }
          block.call(hash)
        else
          @collection = false
          hash.each { |key, value| @metadata_raw[key] = JsonIO.generate(value) }
        end
      end

      def scan_text(reader, &block)
        reader = CharReader.new(reader)
        reader.skip_ws
        first = reader.peek
        if first.nil?
          return
        elsif first != 123 # not an object
          return scan_non_object(reader, &block)
        end

        reader.getc # consume {
        loop do
          reader.skip_ws
          byte = reader.peek
          if byte == 125 # closing brace
            reader.getc
            break
          end
          break if byte.nil?
          if byte == 44
            reader.getc
            next
          end

          close = reader.read_value_raw
          raise RGeo::Error::ParseError, "Invalid GeoJSON object member" unless close.is_a?(String) && close.start_with?('"')

          key = JsonIO.parse(close)
          reader.skip_ws
          colon = reader.getc
          raise RGeo::Error::ParseError, "Invalid GeoJSON object" unless colon == 58

          reader.skip_ws
          if key == "features"
            @saw_features = true
            scan_features_array(reader, &block)
          else
            @metadata_raw[key] = reader.read_value_raw
          end
        end

        @top_level_type = begin
          raw = @metadata_raw["type"]
          raw && JsonIO.parse(raw)
        rescue StandardError
          nil
        end
        @collection = @saw_features || @top_level_type == "FeatureCollection"
        reader.skip_ws
        raise RGeo::Error::ParseError, "Unterminated GeoJSON document" unless reader.eof?
      end

      def scan_non_object(reader, &block)
        raw = reader.read_value_raw
        value = JsonIO.parse(raw)
        if value.is_a?(Hash)
          scan_hash(value, &block)
        elsif value.is_a?(Array)
          @collection = true
          value.each { |feature| block.call(feature) if feature.is_a?(Hash) && feature["type"] == "Feature" }
        else
          @collection = false
        end
      end

      def scan_features_array(reader, &block)
        reader.skip_ws
        opener = reader.getc
        unless opener == 91
          # A non-array features member is treated as an empty collection.
          @metadata_raw["features"] = opener.nil? ? "null" : String(opener)
          return
        end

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
          begin
            feature = JsonIO.parse(raw)
          rescue StandardError
            next
          end
          block.call(feature) if feature.is_a?(Hash) && feature["type"] == "Feature"
        end
        reader.getc # consume ]
      end

      # Byte-oriented JSON reader that refills from an IO in chunks and can
      # discard already-consumed bytes at safe boundaries.
      class CharReader
        CHUNK_SIZE = 65_536
        COMPACT_THRESHOLD = 65_536

        def initialize(io, chunk_size: CHUNK_SIZE)
          @io = io
          @chunk_size = chunk_size
          @buffer = +""
          @position = 0
          @eof = false
        end

        def compact
          return if @position <= COMPACT_THRESHOLD

          @buffer = @buffer.byteslice(@position, @buffer.bytesize - @position) || +""
          @position = 0
        end

        # True once the current buffer is exhausted and the input has reached
        # end-of-file.
        def eof?
          peek.nil?
        end

        def peek
          refill while @position >= @buffer.bytesize && !@eof
          return nil if @position >= @buffer.bytesize

          @buffer.getbyte(@position)
        end

        def getc
          byte = peek
          @position += 1 if byte
          byte
        end

        def skip_ws
          loop do
            byte = peek
            break unless byte == 32 || byte == 9 || byte == 10 || byte == 13
            @position += 1
          end
        end

        # Reads one JSON value and returns its raw source text.
        def read_value_raw
          skip_ws
          start = @position
          byte = peek
          raise RGeo::Error::ParseError, "Unexpected end of GeoJSON input" if byte.nil?

          case byte
          when 34 # string
            read_string_raw
          when 123, 91 # object or array
            depth = 0
            loop do
              byte = getc
              raise RGeo::Error::ParseError, "Unterminated GeoJSON value" if byte.nil?

              case byte
              when 34
                skip_string_body
              when 123, 91
                depth += 1
              when 125, 93
                depth -= 1
                break if depth == 0
              end
            end
            @buffer.byteslice(start, @position - start) || +""
          else
            loop do
              byte = peek
              break if byte.nil? || byte == 44 || byte == 93 || byte == 125 ||
                       byte == 32 || byte == 9 || byte == 10 || byte == 13
              @position += 1
            end
            @buffer.byteslice(start, @position - start) || +""
          end
        end

        # Reads a JSON string (including quotes) and returns its raw source.
        def read_string_raw
          start = @position
          getc # opening quote
          skip_string_body
          @buffer.byteslice(start, @position - start) || +""
        end

        private

        def skip_string_body
          loop do
            byte = getc
            raise RGeo::Error::ParseError, "Unterminated GeoJSON string" if byte.nil?

            case byte
            when 92 # backslash
              getc
            when 34 # closing quote
              break
            end
          end
        end

        def refill
          return if @eof

          chunk = @io.read(@chunk_size)
          if chunk.nil? || chunk.empty?
            @eof = true
          else
            @buffer << chunk
          end
        end
      end
    end
  end
end
