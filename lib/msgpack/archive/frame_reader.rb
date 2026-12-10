module MessagePack
  module Archive
    class FrameFormatError < StandardError
      attr_reader :offset

      def initialize(message, offset = nil)
        @offset = offset
        suffix = offset.nil? ? "" : " at byte #{offset}"
        super("#{message}#{suffix}")
      end
    end

    # A parsed MessagePack node that keeps the exact original bytes. Only the
    # pieces a rewrite could touch are decomposed: array/map headers, ext
    # headers and ext payloads.
    module Node
      def full_bytes
        raise NotImplementedError
      end

      def walk(path = [], &block)
        yield self, path
      end
    end

    class RawNode
      include Node

      attr_reader :kind, :bytes, :value

      def initialize(kind, bytes, value)
        @kind = kind
        @bytes = bytes
        @value = value
      end

      def full_bytes
        @bytes
      end
    end

    class ArrayNode
      include Node

      attr_reader :header, :children

      def initialize(header, children)
        @header = header
        @children = children
      end

      def full_bytes
        @header + @children.map(&:full_bytes).join
      end

      def walk(path = [], &block)
        yield self, path
        @children.each_with_index do |child, index|
          child.walk(path + [index], &block)
        end
      end
    end

    class MapNode
      include Node

      attr_reader :header, :children

      def initialize(header, children)
        @header = header
        @children = children
      end

      def full_bytes
        @header + @children.map(&:full_bytes).join
      end

      def walk(path = [], &block)
        yield self, path
        @children.each_with_index do |child, index|
          child.walk(path + [index], &block)
        end
      end
    end

    class ExtNode
      include Node

      attr_reader :ext_type, :header, :payload, :family

      def initialize(ext_type, header, payload, family)
        @ext_type = ext_type
        @header = header
        @payload = payload
        @family = family
      end

      def full_bytes
        @header + @payload
      end
    end

    module NodePath
      module_function

      def resolve(node, path)
        current = node
        path.each do |index|
          return nil unless current.respond_to?(:children)
          return nil unless index.is_a?(Integer) && index >= 0
          current = current.children[index]
          return nil if current.nil?
        end
        current
      end

      def ext_payload(node, path)
        child = resolve(node, path)
        child.is_a?(ExtNode) ? child.payload : nil
      end
    end

    Frame = Struct.new(:ordinal, :offset, :length, :bytes, :node, keyword_init: true) do
      def full_bytes
        bytes
      end
    end

    # Parses a complete volume as an ordered sequence of MessagePack values.
    # It never interprets extension payloads; that is left to the codecs.
    class FrameReader
      BINARY = Encoding::BINARY

      def self.scan(bytes)
        new(bytes).scan
      end

      def self.parse_value(bytes, offset = 0)
        reader = new(bytes)
        node, position = reader.parse_at(offset, 0)
        [node, position]
      end

      def initialize(bytes)
        @bytes = bytes.dup.force_encoding(BINARY)
        @size = @bytes.bytesize
        @position = 0
      end

      def scan
        frames = []
        while @position < @size
          start = @position
          node = parse_node(0)
          frames << Frame.new(
            ordinal: frames.length,
            offset: start,
            length: @position - start,
            bytes: @bytes.byteslice(start, @position - start).force_encoding(BINARY),
            node: node
          )
        end
        frames
      end

      def parse_at(offset, depth)
        @position = offset
        node = parse_node(depth)
        [node, @position]
      end

      private

      MAX_DEPTH = 256

      def parse_node(depth)
        raise FrameFormatError.new("container nesting is too deep", @position) if depth > MAX_DEPTH

        start = @position
        marker = read_byte

        if marker <= 0x7f
          return RawNode.new(:integer, @bytes.byteslice(start, 1), marker)
        elsif marker >= 0xe0
          return RawNode.new(:integer, @bytes.byteslice(start, 1), marker - 256)
        elsif marker >= 0x80 && marker <= 0x8f
          return parse_map((marker & 0x0f), start, depth)
        elsif marker >= 0x90 && marker <= 0x9f
          return parse_array((marker & 0x0f), start, depth)
        elsif marker >= 0xa0 && marker <= 0xbf
          return parse_string((marker & 0x1f), start)
        end

        case marker
        when 0xc0
          RawNode.new(:nil, slice(start, 1), nil)
        when 0xc1
          raise FrameFormatError.new("reserved MessagePack marker 0xc1", start)
        when 0xc2
          RawNode.new(:bool, slice(start, 1), false)
        when 0xc3
          RawNode.new(:bool, slice(start, 1), true)
        when 0xc4
          parse_binary(read_uint(1), start)
        when 0xc5
          parse_binary(read_uint(2), start)
        when 0xc6
          parse_binary(read_uint(4), start)
        when 0xc7
          parse_ext(read_uint(1), start, :ext8, 2, depth)
        when 0xc8
          parse_ext(read_uint(2), start, :ext16, 3, depth)
        when 0xc9
          parse_ext(read_uint(4), start, :ext32, 4, depth)
        when 0xca
          parse_float(4, start)
        when 0xcb
          parse_float(8, start)
        when 0xcc
          parse_integer(read_uint(1), start, 2)
        when 0xcd
          parse_integer(read_uint(2), start, 3)
        when 0xce
          parse_integer(read_uint(4), start, 5)
        when 0xcf
          parse_integer(read_uint(8), start, 9)
        when 0xd0
          parse_signed(1, start)
        when 0xd1
          parse_signed(2, start)
        when 0xd2
          parse_signed(4, start)
        when 0xd3
          parse_signed(8, start)
        when 0xd4
          parse_fixext(1, start, :fixext1)
        when 0xd5
          parse_fixext(2, start, :fixext2)
        when 0xd6
          parse_fixext(4, start, :fixext4)
        when 0xd7
          parse_fixext(8, start, :fixext8)
        when 0xd8
          parse_fixext(16, start, :fixext16)
        when 0xd9
          parse_string(read_uint(1), start)
        when 0xda
          parse_string(read_uint(2), start)
        when 0xdb
          parse_string(read_uint(4), start)
        when 0xdc
          parse_array(read_uint(2), start, depth)
        when 0xdd
          parse_array(read_uint(4), start, depth)
        when 0xde
          parse_map(read_uint(2), start, depth)
        when 0xdf
          parse_map(read_uint(4), start, depth)
        else
          raise FrameFormatError.new("unknown MessagePack marker 0x#{format('%02x', marker)}", start)
        end
      end

      def parse_array(count, start, depth)
        header_end = @position
        guard_count(count, "array", start)
        children = Array.new(count) { parse_node(depth + 1) }
        ArrayNode.new(@bytes.byteslice(start, header_end - start), children)
      end

      def parse_map(count, start, depth)
        header_end = @position
        guard_count(count, "map", start)
        children = Array.new(count * 2) { parse_node(depth + 1) }
        MapNode.new(@bytes.byteslice(start, header_end - start), children)
      end

      def parse_string(length, start)
        data = read_bytes(length, start)
        value = data.dup.force_encoding(Encoding::UTF_8)
        RawNode.new(:string, @bytes.byteslice(start, @position - start), value)
      end

      def parse_binary(length, start)
        data = read_bytes(length, start)
        RawNode.new(:binary, @bytes.byteslice(start, @position - start), data)
      end

      def parse_float(width, start)
        raw = read_bytes(width, start)
        value = width == 4 ? raw.unpack1("g") : raw.unpack1("G")
        RawNode.new(:float, @bytes.byteslice(start, @position - start), value)
      end

      def parse_integer(value, start, _header_bytes)
        RawNode.new(:integer, @bytes.byteslice(start, @position - start), value)
      end

      def parse_signed(width, start)
        signed = read_uint(width)
        if signed >= (1 << (width * 8 - 1))
          signed -= (1 << (width * 8))
        end
        RawNode.new(:integer, @bytes.byteslice(start, @position - start), signed)
      end

      def parse_ext(length, start, family, _length_bytes, _depth)
        type_byte = read_byte
        type = type_byte >= 128 ? type_byte - 256 : type_byte
        payload = read_bytes(length, start)
        header = @bytes.byteslice(start, @position - start - length)
        ExtNode.new(type, header, payload, family)
      end

      def parse_fixext(length, start, family)
        type_byte = read_byte
        type = type_byte >= 128 ? type_byte - 256 : type_byte
        payload = read_bytes(length, start)
        header = @bytes.byteslice(start, @position - start - length)
        ExtNode.new(type, header, payload, family)
      end

      def guard_count(count, label, start)
        return if count <= @size
        raise FrameFormatError.new("#{label} count #{count} exceeds remaining bytes", start)
      end

      def read_uint(width)
        raw = read_bytes(width, @position)
        case width
        when 1 then raw.getbyte(0)
        when 2 then raw.unpack1("n")
        when 4 then raw.unpack1("N")
        when 8 then raw.unpack1("Q>")
        else raise ArgumentError, "unsupported integer width #{width}"
        end
      end

      def read_byte
        raise FrameFormatError.new("unexpected end of volume", @position) if @position >= @size
        byte = @bytes.getbyte(@position)
        @position += 1
        byte
      end

      def read_bytes(length, start)
        if @position + length > @size
          raise FrameFormatError.new("truncated value needs #{length} bytes", start)
        end
        data = @bytes.byteslice(@position, length)
        @position += length
        data
      end

      def slice(start, length)
        @bytes.byteslice(start, length)
      end
    end
  end
end
