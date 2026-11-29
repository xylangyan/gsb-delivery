# frozen_string_literal: true

module Zip
  module Package
    # The primary name in a package is always stored as CP437 bytes. Java's
    # CP437 decoder, and the one used by the receiving machines, is the IBM437
    # code page.
    CP437 = begin
      Encoding.find('IBM437')
    rescue ArgumentError
      Encoding.find('CP437')
    end

    UTF_8 = Encoding::UTF_8

    module_function

    def cp437_bytes(name)
      value = name.to_s
      value.encode(CP437).b
    rescue Encoding::UndefinedConversionError, Encoding::ConverterNotFoundError => e
      raise InvalidOptionError, "Name #{value.inspect} cannot be encoded as CP437: #{e.message}"
    end

    def cp437_decode(bytes)
      bytes.to_s.b.force_encoding(CP437).encode(UTF_8)
    end

    def unicode_fold(value)
      value.to_s.encode(UTF_8).downcase(:fold)
    rescue Encoding::UndefinedConversionError, Encoding::InvalidByteSequenceError => e
      raise InvalidOptionError, "Lookup name #{value.inspect} is not valid UTF-8: #{e.message}"
    end

    # A B-side path is only usable from the 0x7075 extra field when it is
    # valid UTF-8. This mirrors the B machine's fallback rule.
    def valid_utf8_path(bytes)
      path = bytes.to_s.b.force_encoding(UTF_8)
      path.valid_encoding? ? path : nil
    end

    def utf8_path_bytes(path)
      path.to_s.encode(UTF_8).b
    rescue Encoding::UndefinedConversionError, Encoding::InvalidByteSequenceError => e
      raise InvalidOptionError, "B path #{path.inspect} is not valid UTF-8: #{e.message}"
    end
  end
end
