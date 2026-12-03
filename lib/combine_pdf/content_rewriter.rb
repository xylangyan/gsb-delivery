# -*- encoding : utf-8 -*-
# frozen_string_literal: true
########################################################
## Thoughts from reading the ISO 32000-1:2008
## this file is part of the CombinePDF library and the code
## is subject to the same license.
########################################################

module CombinePDF
  # Raised when a content stream cannot be rewritten without risking data loss.
  #
  # The error carries the location of the unsafe construct so that no partially
  # renamed content stream can be mistaken for valid output.
  class UnsafeContentStreamError < StandardError
    # the byte offset within the decoded (inflated) content stream
    attr_reader :offset
    # the index of the content stream within the page's :Contents array
    attr_reader :stream_index
    # the original indirect object number of the stream, when known
    attr_reader :source_object_id

    def initialize(message, offset: nil, stream_index: nil, source_object_id: nil)
      @offset = offset
      @stream_index = stream_index
      @source_object_id = source_object_id
      location = []
      location << "content stream #{stream_index}" if stream_index
      location << "object #{source_object_id}" unless source_object_id.nil?
      location << "decoded byte offset #{offset}" if offset
      super(location.empty? ? message : "#{message} (#{location.join(', ')})")
    end
  end

  # @!visibility private
  # Token aware resource-name rewriting for PDF content streams.
  #
  # PDF names are only resource names when they are used as operands of the
  # relevant operator (Tf, Do, gs, ...). A plain byte replacement would also
  # hit literal strings, inline image data and longer names that happen to
  # share a prefix (for example /R and /R0). This rewriter walks the lexical
  # structure of the stream instead.
  module ContentStreamRewriter
    # PDF white-space characters.
    WHITE_SPACE = [0x00, 0x09, 0x0A, 0x0C, 0x0D, 0x20].freeze
    # PDF delimiters that terminate a regular token.
    DELIMITERS = [0x28, 0x29, 0x3C, 0x3E, 0x5B, 0x5D, 0x7B, 0x7D, 0x2F, 0x25].freeze
    # Operators that refer to a resource dictionary and the operand position
    # that holds the resource name. A position of -2 means "the operand before
    # the final operand" (used by Tf, where the final operand is the size).
    RESOURCE_OPERATORS = {
      'Tf' => [:Font, -2],
      'Do' => [:XObject, -1],
      'gs' => [:ExtGState, -1],
      'sh' => [:Shading, -1],
      'CS' => [:ColorSpace, -1],
      'cs' => [:ColorSpace, -1],
      # A pattern name is the last operand of scn/SCN when a Pattern color
      # space is active; color components are numeric, not names.
      'SCN' => [:Pattern, -1],
      'scn' => [:Pattern, -1],
      # BDC/DP take a tag name followed by a property list (dictionary) or a
      # Properties resource name.
      'BDC' => [:Properties, -1],
      'DP' => [:Properties, -1]
    }.freeze

    # Rewrite a content stream by replacing resource names using per-resource
    # category mappings.
    #
    # data:: the uncompressed content stream bytes.
    # resource_maps:: a Hash of category => { old_name => new_name }, where
    #                 category is a Symbol such as :Font or :XObject.
    # stream_index:: optional index used only for error reporting.
    #
    # returns the rewritten binary string. Raises UnsafeContentStreamError if
    # the lexical structure (most notably an inline image) cannot be followed
    # safely.
    def self.rewrite(data, resource_maps, stream_index: nil, source_object_id: nil)
      Rewriter.new(data, resource_maps, stream_index, source_object_id).rewrite
    end

    # Internal lexical rewriter.
    class Rewriter
      def initialize(data, resource_maps, stream_index = nil, source_object_id = nil)
        @data = data.to_s.dup.force_encoding(Encoding::ASCII_8BIT)
        @length = @data.bytesize
        @maps = resource_maps || {}
        @stream_index = stream_index
        @source_object_id = source_object_id
        @pos = 0
        @operands = []
        @replacements = []
      end

      def rewrite
        while @pos < @length
          byte = @data.getbyte(@pos)
          if white_space?(byte)
            @pos += 1
          elsif byte == 0x25 # %
            skip_comment
          elsif byte == 0x28 # (
            start = @pos
            skip_literal_string
            @operands << [:other, start, @pos]
          elsif byte == 0x2F # /
            start = @pos
            name = scan_name
            @operands << [:name, start, @pos, name]
          elsif byte == 0x3C # <
            start = @pos
            if next_byte == 0x3C
              skip_compound('>>')
            else
              skip_hex_string
            end
            @operands << [:other, start, @pos]
          elsif byte == 0x5B # [
            start = @pos
            skip_compound(']')
            @operands << [:other, start, @pos]
          elsif byte == 0x5D || byte == 0x3E || byte == 0x29 || byte == 0x7B || byte == 0x7D
            unsafe!('unexpected closing delimiter', @pos)
          else
            start = @pos
            token = scan_keyword
            if value_token?(token)
              @operands << [:value, start, @pos, token]
            else
              if token == 'BI'
                skip_inline_image(@pos)
              else
                handle_operator(token, @operands)
              end
              @operands = []
            end
          end
        end
        apply_replacements
      end

      protected

      def unsafe!(message, offset)
        raise UnsafeContentStreamError.new(message, offset: offset, stream_index: @stream_index, source_object_id: @source_object_id)
      end

      def white_space?(byte)
        WHITE_SPACE.include?(byte)
      end

      def delimiter?(byte)
        DELIMITERS.include?(byte)
      end

      def next_byte
        return nil if @pos + 1 >= @length
        @data.getbyte(@pos + 1)
      end

      def skip_comment
        @pos += 1
        while @pos < @length
          byte = @data.getbyte(@pos)
          break if byte == 0x0A || byte == 0x0D
          @pos += 1
        end
      end

      def skip_white_space_and_comments
        loop do
          break if @pos >= @length
          byte = @data.getbyte(@pos)
          if white_space?(byte)
            @pos += 1
          elsif byte == 0x25
            skip_comment
          else
            break
          end
        end
      end

      # Scans a name and returns its decoded Symbol value. The caller records
      # the raw source range, so unmatched names are kept byte-for-byte.
      def scan_name
        start = @pos + 1
        pos = start
        while pos < @length
          byte = @data.getbyte(pos)
          break if white_space?(byte) || delimiter?(byte)
          pos += 1
        end
        raw = @data.byteslice(start, pos - start) || ''
        @pos = pos
        raw.gsub(/\#[0-9a-fA-F]{2}/) { |match| match[1, 2].hex.chr }.to_sym
      end

      def scan_keyword
        start = @pos
        while @pos < @length
          byte = @data.getbyte(@pos)
          break if white_space?(byte) || delimiter?(byte)
          @pos += 1
        end
        unsafe!('empty token', start) if @pos == start
        @data.byteslice(start, @pos - start)
      end

      def value_token?(token)
        return true if token == 'true' || token == 'false' || token == 'null'
        !!token.match(/\A[+\-]?(?:\d+\.?\d*|\.\d+)\z/)
      end

      def skip_literal_string
        start = @pos
        depth = 0
        while @pos < @length
          byte = @data.getbyte(@pos)
          if byte == 0x5C # backslash
            @pos += 2
            next
          elsif byte == 0x28 # (
            depth += 1
          elsif byte == 0x29 # )
            depth -= 1
            if depth.zero?
              @pos += 1
              return
            end
          end
          @pos += 1
        end
        unsafe!('unterminated literal string', start)
      end

      def skip_hex_string
        start = @pos
        @pos += 1
        while @pos < @length
          byte = @data.getbyte(@pos)
          if byte == 0x3E # >
            @pos += 1
            return
          elsif white_space?(byte) || /\A[0-9a-fA-F]\z/.match?(@data.byteslice(@pos, 1))
            @pos += 1
          else
            unsafe!('invalid byte in hexadecimal string', @pos)
          end
        end
        unsafe!('unterminated hexadecimal string', start)
      end

      # Skips a balanced array or dictionary without interpreting names inside
      # it as resources. Nested dictionaries and arrays are supported.
      def skip_compound(closer)
        start = @pos
        stack = [closer]
        @pos += (closer == '>>' ? 2 : 1)
        until stack.empty?
          unsafe!('unterminated compound object', start) if @pos >= @length
          byte = @data.getbyte(@pos)
          if byte == 0x28 # (
            skip_literal_string
          elsif byte == 0x3C # <
            if next_byte == 0x3C
              stack << '>>'
              @pos += 2
            else
              skip_hex_string
            end
          elsif byte == 0x5B # [
            stack << ']'
            @pos += 1
          elsif byte == 0x5D # ]
            unsafe!('unbalanced array', @pos) unless stack.last == ']'
            stack.pop
            @pos += 1
          elsif byte == 0x3E # >
            unless stack.last == '>>' && next_byte == 0x3E
              unsafe!('unbalanced dictionary', @pos)
            end
            stack.pop
            @pos += 2
          elsif byte == 0x25 # %
            skip_comment
          elsif byte == 0x2F # /
            scan_name
          else
            @pos += 1
          end
        end
      end

      # Inline images are the dangerous part of a content stream: their data
      # can contain spaces, names and the letters EI. The only safe way to find
      # the end is to compute the data length from the image dictionary.
      def skip_inline_image(after_bi)
        @pos = after_bi
        dictionary = {}
        found_id = false
        until found_id
          skip_white_space_and_comments
          unsafe!('unterminated inline image dictionary', after_bi) if @pos >= @length
          byte = @data.getbyte(@pos)
          if byte == 0x2F # /
            key = scan_name
            skip_white_space_and_comments
            dictionary[key] = scan_inline_image_value
          else
            token_start = @pos
            token = scan_keyword
            if token == 'ID'
              found_id = true
              # the ID operator must be followed by a single white-space
              unsafe!('inline image ID is not followed by white-space', @pos) unless white_space?(@data.getbyte(@pos))
              @pos += 1
            else
              unsafe!('invalid inline image dictionary entry', token_start)
            end
          end
        end
        length = inline_image_data_length(dictionary, @pos)
        data_start = @pos
        @pos += length
        unsafe!('inline image data runs past the content stream', data_start) if @pos > @length
        # white-space is required before EI; allow comments but never scan the
        # image data itself for the EI letters.
        whitespace_offset = @pos
        skip_white_space_and_comments
        if @pos + 2 > @length || @data.byteslice(@pos, 2) != 'EI'
          unsafe!('inline image does not end with EI at the computed data length', whitespace_offset)
        end
        @pos += 2
      end

      def scan_inline_image_value
        unsafe!('missing inline image value', @pos) if @pos >= @length
        byte = @data.getbyte(@pos)
        if byte == 0x2F # /
          scan_name
        elsif byte == 0x28 # (
          start = @pos
          skip_literal_string
          @data.byteslice(start, @pos - start)
        elsif byte == 0x3C # <
          if next_byte == 0x3C
            skip_compound('>>')
            nil
          else
            start = @pos
            skip_hex_string
            @data.byteslice(start, @pos - start)
          end
        elsif byte == 0x5B # [
          scan_inline_image_array
        else
          start = @pos
          token = scan_keyword
          case token
          when 'true' then true
          when 'false' then false
          when 'null' then nil
          else
            if token.match(/\A[+\-]?(?:\d+\.?\d*|\.\d+)\z/)
              token.include?('.') ? token.to_f : token.to_i
            else
              unsafe!('invalid inline image value', start)
            end
          end
        end
      end

      # Parses an array used as an inline-image value. Individual entries are
      # values (a name, a nested array, or a number/string), which is enough to
      # compute image length for Indexed and ICCBased color spaces.
      def scan_inline_image_array
        @pos += 1
        items = []
        loop do
          skip_white_space_and_comments
          unsafe!('unterminated inline image array', @pos) if @pos >= @length
          byte = @data.getbyte(@pos)
          break if byte == 0x5D # ]
          if byte == 0x3C && next_byte == 0x3C
            skip_compound('>>')
            items << nil
          else
            items << scan_inline_image_value
          end
        end
        @pos += 1
        items
      end

      def inline_image_data_length(dictionary, offset)
        if dictionary.key?(:F) || dictionary.key?(:Filter)
          unsafe!('filtered inline images cannot be measured safely', offset)
        end
        if dictionary.key?(:D) || dictionary.key?(:Decode) || dictionary.key?(:DP) || dictionary.key?(:DecodeParms)
          unsafe!('inline image decode parameters cannot be measured safely', offset)
        end
        width = dictionary[:W]
        height = dictionary[:H]
        unless width.is_a?(Integer) && height.is_a?(Integer) && width >= 0 && height >= 0
          unsafe!('inline image is missing a valid W/H', offset)
        end
        if dictionary[:IM] == true
          bits = dictionary[:BPC] || dictionary[:BitsPerComponent] || 1
          unless bits.is_a?(Integer) && [1, 2, 4, 8, 16].include?(bits)
            unsafe!('inline image mask has an unsupported BitsPerComponent', offset)
          end
          return ((width * bits + 7) / 8) * height
        end
        color_space = dictionary[:CS] || dictionary[:ColorSpace]
        components = inline_image_components(color_space, offset)
        bits = dictionary.key?(:BPC) ? dictionary[:BPC] : (dictionary[:BitsPerComponent] || 8)
        unless bits.is_a?(Integer) && [1, 2, 4, 8, 16].include?(bits)
          unsafe!('inline image has an unsupported BitsPerComponent', offset)
        end
        row_bytes = (width * components * bits + 7) / 8
        row_bytes * height
      end

      def inline_image_components(color_space, offset)
        if color_space.is_a?(Symbol) && color_space.to_s.start_with?('#')
          # a name that could not be decoded inside an array value
          unsafe!('inline image has an invalid ColorSpace', offset)
        end
        case color_space
        when :G, :DeviceGray, :CalGray
          1
        when :RGB, :DeviceRGB, :CalRGB, :Lab
          3
        when :CMYK, :DeviceCMYK
          4
        when :I, :Indexed
          # An Indexed image stores one palette index per component.
          1
        when Array
          # [/Indexed <base> <hival> <lookup>] → one index per component;
          # [/ICCBased <stream>] → N from the profile stream's /N.
          family = color_space[0]
          if family == :Indexed || family == :I
            1
          elsif family == :ICCBased
            profile = color_space[1]
            unsafe!('inline image ICCBased profile is not available', offset) unless profile.is_a?(Hash)
            n = profile[:N]
            unless n.is_a?(Integer) && (1..4).cover?(n)
              unsafe!('inline image ICCBased profile has an invalid N', offset)
            end
            n
          elsif family == :DeviceN
            names = color_space[1]
            unless names.is_a?(Array) && names.length.between?(1, 4)
              unsafe!('inline image DeviceN has an invalid colorant list', offset)
            end
            names.length
          else
            unsafe!('inline image has an unsupported ColorSpace array', offset)
          end
        else
          unsafe!('inline image has an unsupported or missing ColorSpace', offset)
        end
      end

      def handle_operator(operator, operands)
        resource_operator = RESOURCE_OPERATORS[operator]
        return unless resource_operator
        category, position = resource_operator
        # For BDC/DP, a single operand is a tag and the properties operand is
        # absent; never treat the tag itself as a Properties resource.
        return if (operator == 'BDC' || operator == 'DP') && operands.length < 2
        operand = operands[position]
        return unless operand && operand[0] == :name
        mapping = @maps[category]
        return unless mapping
        new_name = mapping[operand[3]]
        return unless new_name
        @replacements << [operand[1], operand[2], "/#{new_name}"]
      end

      def apply_replacements
        return @data.dup if @replacements.empty?
        @replacements.sort_by! { |replacement| replacement[0] }
        previous_end = -1
        @replacements.each do |start, finish, _replacement|
          unsafe!('overlapping resource name replacements', start) if start < previous_end
          previous_end = finish
        end
        out = @data.dup
        @replacements.reverse_each do |start, finish, replacement|
          out[start...finish] = replacement
        end
        out
      end
    end
  end
end
