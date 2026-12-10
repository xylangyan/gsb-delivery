require "digest"

module MessagePack
  module Archive
    class PayloadFormatError < StandardError; end

    module PayloadFormat
      DEFAULT_DEFINITIONS = {
        "count8be" => { "kind" => "uint", "width" => 1, "endian" => "big" },
        "count16be" => { "kind" => "uint", "width" => 2, "endian" => "big" },
        "count32be" => { "kind" => "uint", "width" => 4, "endian" => "big" },
        "count16le" => { "kind" => "uint", "width" => 2, "endian" => "little" },
        "count32le" => { "kind" => "uint", "width" => 4, "endian" => "little" }
      }.freeze

      FORMATS = {
        "uint" => Struct.new(:width, :endian) do
          def min
            0
          end

          def max
            (1 << (width * 8)) - 1
          end

          def covers?(value)
            value.is_a?(Integer) && value >= min && value <= max
          end

          def pack_template
            {
              1 => { "big" => "C", "little" => "C" },
              2 => { "big" => "n", "little" => "v" },
              4 => { "big" => "N", "little" => "V" },
              8 => { "big" => "Q>", "little" => "Q<" }
            }.fetch(width).fetch(endian)
          end

          def decode(payload)
            bytes = payload.dup.force_encoding(Encoding::BINARY)
            if bytes.bytesize != width
              raise PayloadFormatError,
                    "payload is #{bytes.bytesize} bytes, format needs #{width}"
            end

            width == 1 ? bytes.getbyte(0) : bytes.unpack1(pack_template)
          end

          def encode(value)
            raise PayloadFormatError, "value #{value.inspect} is not an integer" unless value.is_a?(Integer)

            unless covers?(value)
              raise PayloadFormatError, "value #{value} is outside #{min}..#{max}"
            end

            [value].pack(pack_template)
          end
        end
      }.freeze

      module_function

      def build(definitions = {})
        all = DEFAULT_DEFINITIONS.merge(definitions || {})
        all.each_with_object({}) do |(name, definition), formats|
          formats[name] = build_one(name, definition)
        end
      end

      def build_one(name, definition)
        raise PayloadFormatError, "payload format #{name.inspect} must be an object" unless definition.is_a?(Hash)

        kind = definition.fetch("kind", "uint")
        klass = FORMATS[kind]
        raise PayloadFormatError, "unknown payload format kind #{kind.inspect}" unless klass

        width = Integer(definition.fetch("width"))
        endian = definition.fetch("endian", "big")
        unless %w[big little].include?(endian)
          raise PayloadFormatError, "payload format #{name} has unknown endian #{endian.inspect}"
        end
        unless [1, 2, 4, 8].include?(width)
          raise PayloadFormatError, "payload format #{name} has unsupported width #{width}"
        end

        klass.new(width, endian)
      rescue ArgumentError, KeyError => error
        raise PayloadFormatError, "invalid payload format #{name.inspect}: #{error.message}"
      end

      def decode(name, formats, payload)
        format = formats[name]
        raise PayloadFormatError, "unknown payload format #{name.inspect}" unless format

        format.decode(payload)
      end

      def encode(name, formats, value)
        format = formats[name]
        raise PayloadFormatError, "unknown payload format #{name.inspect}" unless format

        format.encode(value)
      end

      def covers?(name, formats, value)
        format = formats[name]
        raise PayloadFormatError, "unknown payload format #{name.inspect}" unless format

        format.covers?(value)
      end

      def same_payload?(name, formats, left, right)
        encode(name, formats, left).force_encoding(Encoding::BINARY) ==
          encode(name, formats, right).force_encoding(Encoding::BINARY)
      end
    end
  end
end
