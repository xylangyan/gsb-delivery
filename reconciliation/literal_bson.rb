# frozen_string_literal: true

# Minimal literal BSON codec for the GSB1109-PERSONAL-60080 reconciliation.
#
# The stock bson-ruby Regexp::Raw compiles its pattern in #to_bson,
# #as_extended_json, #bson_type and even #respond_to?, so ordinary serialization
# would execute the patterns under test. This codec writes and reads the exact
# bytes for the small set of element types in the samples without calling any
# compiling method.

module LiteralBSON
  module_function

  def cstring(value)
    raise ArgumentError, 'cstring contains a null byte' if value.include?("\x00")
    "#{value}\x00".b
  end

  def string(value)
    bytes = value.b
    [bytes.bytesize + 1].pack('V') + bytes + "\x00".b
  end

  # A value is a tuple: [:string, s], [:document, pairs], [:array, values],
  # [:regex, pattern, options].
  def value_bytes(value)
    case value[0]
    when :string
      string(value[1])
    when :document
      document(value[1])
    when :array
      document(value[1].each_with_index.map { |item, index| [index.to_s, item] })
    when :regex
      cstring(value[1]) + cstring(value[2])
    else
      raise ArgumentError, "unknown literal value tag #{value[0].inspect}"
    end
  end

  def type_byte(value)
    case value[0]
    when :string then "\x02".b
    when :document then "\x03".b
    when :array then "\x04".b
    when :regex then "\x0b".b
    else
      raise ArgumentError, "unknown literal value tag #{value[0].inspect}"
    end
  end

  def document(pairs)
    body = pairs.map { |key, value| element(type_byte(value), key, value) }.join
    [body.bytesize + 5].pack('V') + body + "\x00".b
  end

  def element(type, key, value)
    type + cstring(key) + value_bytes(value)
  end

  # Returns [[type_byte, key, value_string_or_tree], ...]. Regex values are
  # returned as [:regex, pattern, options]; documents as [:document, pairs].
  def parse_document(bytes)
    bytes = bytes.b
    length = bytes[0, 4].unpack1('V')
    raise "declared length #{length} != actual #{bytes.bytesize}" unless length == bytes.bytesize
    parse_elements(bytes, 4, length - 1)
  end

  def parse_elements(bytes, offset, stop)
    list = []
    while offset < stop
      type = bytes.getbyte(offset).chr
      key, value_offset = read_cstring(bytes, offset + 1)
      value, offset = parse_value(bytes, value_offset, type)
      list << [type, key, value]
    end
    list
  end

  def read_cstring(bytes, offset)
    terminator = bytes.index("\x00", offset)
    raise "unterminated cstring at #{offset}" if terminator.nil?
    [bytes[offset...terminator], terminator + 1]
  end

  def parse_value(bytes, offset, type)
    case type.ord
    when 0x02
      length = bytes[offset, 4].unpack1('V')
      [[:string, bytes[offset + 4, length - 1]], offset + 4 + length]
    when 0x03
      length = bytes[offset, 4].unpack1('V')
      nested = parse_document(bytes[offset, length]).map { |_type, key, value| [key, value] }
      [[:document, nested], offset + length]
    when 0x04
      length = bytes[offset, 4].unpack1('V')
      [[:array, parse_document(bytes[offset, length])], offset + length]
    when 0x0B
      pattern, after_pattern = read_cstring(bytes, offset)
      options, after_options = read_cstring(bytes, after_pattern)
      [[:regex, pattern, options], after_options]
    else
      raise "unscannable BSON type 0x#{type.ord.to_s(16)} at #{offset}"
    end
  end

  def element_type_map(bytes)
    parse_document(bytes).map do |type, key, value|
      { 'key' => key, 'type' => format('0x%02x', type.ord), 'value' => value }
    end
  end

  # Wrap a single literal value in a one-field document.
  def wrap(value, key = 'v')
    document([[key, value]])
  end

  # Extract the single wrapped value.
  def unwrap(bytes)
    list = parse_document(bytes)
    raise "expected one element, got #{list.length}" unless list.length == 1
    list[0][2]
  end

  def to_plain(value)
    case value[0]
    when :string
      value[1]
    when :document
      Hash[value[1].map { |key, item| [key, to_plain(item)] }]
    when :array
      value[1].map { |_type, _key, item| to_plain(item) }
    when :regex
      { '$regularExpression' => { 'pattern' => value[1], 'options' => value[2] } }
    else
      raise ArgumentError, "no plain form for #{value[0].inspect}"
    end
  end

  def canonical_extended_json(value)
    to_plain(value)
  end
end
