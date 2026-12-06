# frozen_string_literal: true

# Released under the MIT License.

require 'stringio'

module Multipart
  module Post
    # A strict multipart/form-data parser used by the preflight check and the
    # local receiver.  It implements the same delimiter recognition rule as the
    # receiving device: a line beginning with "--" + boundary is a delimiter
    # only when it is at the start of the body or follows CRLF, and only when it
    # is followed by CRLF or "--".
    module Parser
      class Error < StandardError
        attr_reader :offset

        def initialize(message, offset = nil)
          super(message)
          @offset = offset
        end
      end

      class Part
        attr_reader :headers, :body, :name, :filename, :content_type, :content_length

        def initialize(headers:, body:)
          @headers = headers
          @body = body.b

          disposition = header_value(headers, 'content-disposition')
          @name = disposition && disposition[/name="((?:\\.|[^"])*)"/, 1]
          @filename = disposition && disposition[/filename="((?:\\.|[^"])*)"/, 1]
          @name = unescape_quoted(@name) if @name
          @filename = unescape_quoted(@filename) if @filename

          @content_type = header_value(headers, 'content-type')
          length = header_value(headers, 'content-length')
          @content_length = length ? Integer(length, 10) : nil
        end

        def field?
          !@filename
        end

        def file?
          !@filename.nil?
        end

        def bytesize
          @body.bytesize
        end

        private

        def header_value(headers, name)
          headers.each do |key, value|
            return value if key.to_s.downcase == name
          end

          nil
        end

        def unescape_quoted(value)
          value.gsub(/\\(.)/, '\1')
        end
      end

      module_function

      def parse(body, boundary)
        body = body.to_s.b
        boundary = boundary.to_s.b

        if boundary.empty?
          raise Error.new("multipart boundary is empty")
        end

        opening = "--#{boundary}\r\n".b
        unless body.start_with?(opening)
          raise Error.new("body does not start with the declared boundary", 0)
        end

        parts = []
        position = opening.bytesize

        loop do
          header_end = body.index("\r\n\r\n".b, position)
          unless header_end
            raise Error.new("part headers are not terminated", position)
          end

          header_block = body.byteslice(position, header_end - position)
          headers = parse_headers(header_block, position)
          payload_start = header_end + 4

          # Start scanning at the last CRLF of the header terminator so that a
          # delimiter at the very beginning of the payload is recognized (the
          # receiving device treats that position as "immediately after CRLF").
          delimiter = find_delimiter(body, boundary, header_end + 2)
          unless delimiter
            raise Error.new("part body is not terminated by the declared boundary", payload_start)
          end

          if delimiter < payload_start
            payload = "".b
          else
            payload = body.byteslice(payload_start, delimiter - payload_start)
          end
          part = Part.new(headers: headers, body: payload)

          if part.content_length && part.content_length != part.bytesize
            raise Error.new(
              "part Content-Length #{part.content_length} does not match #{part.bytesize} received bytes",
              payload_start
            )
          end

          parts << part

          # +delimiter+ points at the CRLF preceding "--" + boundary.
          follower_start = delimiter + 2 + 2 + boundary.bytesize
          follower = body.byteslice(follower_start, 2)

          case follower
          when "\r\n"
            position = follower_start + 2
          when "--"
            # The closing delimiter itself.  The library writes
            # "--boundary--\r\n"; accept an epilogue after that as well.
            closing = follower_start + 2
            if closing < body.bytesize
              unless body.byteslice(closing, 2) == "\r\n"
                raise Error.new("closing boundary is not followed by CRLF", closing)
              end
            end
            return parts
          else
            raise Error.new("boundary is not followed by CRLF or --", follower_start)
          end
        end
      end

      def parse_headers(block, offset)
        headers = {}
        last_name = nil

        block.split("\r\n".b, -1).each do |line|
          if line.empty?
            raise Error.new("unexpected empty header line", offset)
          end

          if line.start_with?(" ", "\t") && last_name
            headers[last_name] << " " << line.strip
            next
          end

          match = line.match(/\A([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*(.*)\z/n)
          unless match
            raise Error.new("malformed part header: #{line.inspect}", offset)
          end

          last_name = match[1]
          headers[last_name] = match[2]
        end

        headers
      end

      def find_delimiter(body, boundary, from)
        marker = "\r\n--#{boundary}".b
        follower_offset = marker.bytesize
        index = from

        while (candidate = body.index(marker, index))
          follower = body.byteslice(candidate + follower_offset, 2)

          if follower == "\r\n" || follower == "--"
            return candidate
          end

          index = candidate + 1
        end

        nil
      end
    end
  end
end
