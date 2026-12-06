# frozen_string_literal: true

# Released under the MIT License.

require 'stringio'

require_relative 'parts'
require_relative 'parser'
require_relative 'spool'

module Multipart
  module Post
    # Preflight a whole multipart batch before any request is sent.
    #
    # A batch is an ordered list of fields and files.  Files are
    # length-declared, single-read sources.  Preflight spools each file once
    # (a local re-readable copy) and then evaluates the approved boundaries in
    # preference order.
    #
    # The delimiter rule matches the receiving device:
    #
    #   - a delimiter occurs at the start of a file body, or immediately after
    #     CRLF, and is "--" + boundary;
    #   - it must be followed by CRLF or "--";
    #   - the CRLF appended by the library after the file is part of the body
    #     for this check.
    #
    # A boundary that only collides with a normal, generated delimiter (the one
    # written before the next part or the epilogue) is acceptable.
    class Preflight
      class InvalidBatch < StandardError
        attr_reader :batch, :reason

        def initialize(reason, batch = nil)
          @batch = batch
          @reason = reason
          super(reason)
        end
      end

      class LengthMismatch < InvalidBatch; end
      class NoBoundary < InvalidBatch; end
      class CapacityExceeded < InvalidBatch; end
      class InvalidBoundary < InvalidBatch; end
      class InvalidValue < InvalidBatch; end
      class UseEntryError < InvalidBatch; end

      # One ordered entry in a batch.
      #
      # +value+ is a String for a normal field, or an object responding to
      # +read+, +original_filename+ and +content_type+ for a file (for example
      # UploadIO).  Plain IOs can be used together with +filename+ and
      # +content_type+.
      #
      # +length+ is the declared file length.  When omitted it is taken from
      # the file object.
      # A batch entry.  +value+ is a plain String for a field, an UploadIO, or
      # an IO paired with +filename+/+content_type+.  +length+ is the declared
      # byte length for files.
      class Entry
        attr_reader :name, :value, :length, :headers

        def initialize(name, value, length: nil, headers: {}, filename: nil, content_type: nil)
          @name = name
          @value = value
          @length = length
          @headers = headers

          if filename || content_type
            @value = FileSource.new(value, filename || "upload", content_type || "application/octet-stream")
          end
        end

        def file?
          !@value.is_a?(String) || Parts::Part.file?(@value)
        end

        def field?
          !file?
        end

        def declared_length
          @length || inferred_length
        end

        def materialise!(temp_dir: nil)
          return self unless file?

          # A plain IO lacks the UploadIO metadata; wrap it now so FilePart can
          # read it.
          unless Parts::Part.file?(@value)
            @value = FileSource.new(@value, "attachment.bin", "application/octet-stream")
          end

          declared = declared_length

          if @spool.nil?
            begin
              @spool = Spool.new(@value, temp_dir: temp_dir, expected_length: declared)
            rescue Spool::LengthMismatch => error
              raise LengthMismatch.new(error.message, nil)
            end
          elsif declared && declared != @spool.length
            raise LengthMismatch.new(
              "file #{@name.inspect} declared #{declared} bytes but source yielded #{@spool.length}",
              nil
            )
          end

          @spool.rewind
          self
        end

        def spool
          @spool
        end

        def build_part(boundary)
          # Always build the real library part from the local spool, so the
          # emitted headers and Content-Length are the library's own output.
          source = file? ? SpoolIO.new(@spool, @value) : @value
          @spool&.rewind
          Parts::Part.new(boundary, @name, source, @headers)
        end

        def close
          @spool&.close
          @spool = nil
        end

        private

        def inferred_length
          if @value.is_a?(String)
            @value.bytesize
          elsif @value.respond_to?(:length)
            @value.length
          elsif @value.respond_to?(:size)
            @value.size
          elsif @value.respond_to?(:local_path)
            File.size(@value.local_path)
          end
        end
      end

      # Wraps a plain IO with the metadata FilePart expects.
      class FileSource
        attr_reader :io, :original_filename, :content_type

        def initialize(io, filename, content_type)
          @io = io
          @original_filename = File.basename(filename.to_s)
          @content_type = content_type
        end

        def read(length = nil, outbuf = nil)
          @io.read(length, outbuf)
        end

        def length
          if @io.respond_to?(:length)
            @io.length
          elsif @io.respond_to?(:size)
            @io.size
          end
        end
        alias size length
      end

      # Presents a Spool with the UploadIO metadata the original source had.
      class SpoolIO
        def initialize(spool, original)
          @spool = spool
          @original = original
        end

        def read(length = nil, outbuf = nil)
          @spool.read(length, outbuf)
        end

        def rewind
          @spool.rewind
        end

        def close
        end

        def length
          @spool.length
        end
        alias size length

        def local_path
          @spool.local_path
        end

        def original_filename
          if @original.respond_to?(:original_filename)
            @original.original_filename
          elsif @original.respond_to?(:path)
            File.basename(@original.path)
          else
            "upload"
          end
        end

        def content_type
          @original.respond_to?(:content_type) ? @original.content_type : "application/octet-stream"
        end

        def opts
          @original.respond_to?(:opts) ? @original.opts : {}
        end
      end

      # A planned volume.  +body+ is the exact multipart payload.  +index+ is
      # the zero-based volume index in the batch.
      class Volume
        attr_reader :number, :boundary, :body, :entries, :index, :first_entry, :last_entry

        def initialize(number:, boundary:, body:, entries:, index:, first_entry:, last_entry:)
          @number = number
          @boundary = boundary
          @body = body
          @entries = entries
          @index = index
          @first_entry = first_entry
          @last_entry = last_entry
        end

        def bytesize
          @body.bytesize
        end
        alias length bytesize

        def content_type
          "multipart/form-data; boundary=#{@boundary}"
        end

        def content_length
          @body.bytesize
        end

        # The device's whole-volume receipt number is one-based.
        def device_number
          @number + 1
        end

        def to_io
          StringIO.new(@body.b)
        end
      end

      attr_reader :entries, :boundaries, :batch, :max_bytes

      # @param entries [Array<Entry>] ordered fields and files
      # @param boundaries [Array<String>] approved boundaries, in preference order
      # @param max_bytes [Integer, nil] maximum size of one request body
      # @param batch [#to_s] identifier used for receipts
      def initialize(entries, boundaries:, max_bytes: nil, batch: nil, temp_dir: nil)
        @entries = build_entries(entries)
        @boundaries = boundaries.map(&:to_s)
        @max_bytes = max_bytes
        @batch = batch
        @temp_dir = temp_dir
        @volumes = nil
      end

      # Build a preflight from ordered parameters.  +params+ may be a Hash
      # (insertion order is preserved), an Array of [name, value] pairs, or an
      # Array of Entry/Hash values.  For duplicate field names use an explicit
      # Entry list.
      def self.from_params(params, boundaries:, max_bytes: nil, batch: nil, temp_dir: nil)
        pairs =
          if params.is_a?(Hash)
            params.map {|name, value| [name, value] }
          else
            params
          end

        entries = pairs.flat_map do |pair|
          if pair.is_a?(Entry) || pair.is_a?(Hash)
            [pair]
          else
            name, value, length, headers = pair
            if value.is_a?(Array) && !Parts::Part.file?(value)
              value.map {|item| Entry.new(name, item) }
            else
              [Entry.new(name, value, length: length, headers: headers || {})]
            end
          end
        end

        new(entries, boundaries: boundaries, max_bytes: max_bytes, batch: batch, temp_dir: temp_dir)
      end

      def materialise!
        validate_boundaries!
        validate_entries!
        @entries.each {|entry| entry.materialise!(temp_dir: @temp_dir) }
        self
      end

      # The planned volumes, or nil before #plan!.
      def volumes
        @volumes
      end

      # Plan the batch.  This never sends anything.  If no approved boundary
      # works, raises NoBoundary and leaves no partially written volume.
      def plan!
        return self if @volumes

        materialise!

        plans = best_plans
        unless plans
          @volumes = nil

          if capacity_infeasible?
            raise CapacityExceeded.new(
              "no entry can fit within #{@max_bytes} bytes", @batch
            )
          end

          raise NoBoundary.new("no approved boundary produces a valid batch", @batch)
        end

        @volumes = plans.each_with_index.map do |segment, number|
          first, last, boundary, _size = segment
          body = build_body(first, last, boundary)

          Volume.new(
            number: number,
            boundary: boundary,
            body: body,
            entries: @entries[first..last],
            index: number,
            first_entry: first,
            last_entry: last
          )
        end

        self
      end

      def valid?
        plan!
        true
      rescue InvalidBatch
        false
      end

      # Boundaries that do not collide with the given entry range.
      def viable_boundaries(first = 0, last = @entries.size - 1)
        @boundaries.select {|boundary| entries_valid?(first, last, boundary) }
      end

      def close
        cleanup
      end

      private

      def validate_boundaries!
        if @boundaries.empty?
          raise InvalidBoundary.new("at least one approved boundary is required", @batch)
        end

        @boundaries.each do |boundary|
          unless boundary.match?(/\A[A-Za-z0-9]+\z/)
            raise InvalidBoundary.new("boundary #{boundary.inspect} is not ASCII alphanumeric", @batch)
          end
        end
      end

      def validate_entries!
        @entries.each do |entry|
          if entry.file?
            if entry.declared_length.nil?
              raise LengthMismatch.new("file #{entry.name.inspect} has no declared length", @batch)
            end
          else
            value = entry.value

            unless value.is_a?(String)
              raise InvalidValue.new("field #{entry.name.inspect} value must be a String", @batch)
            end

            if value.include?("\n") || value.include?("\r")
              raise InvalidValue.new("field #{entry.name.inspect} value contains a line break", @batch)
            end

            if value.start_with?("--")
              raise InvalidValue.new("field #{entry.name.inspect} value starts with --", @batch)
            end
          end
        end
      end

      def build_entries(entries)
        entries.map do |entry|
          case entry
          when Entry
            entry
          when Array
            Entry.new(entry[0], entry[1], length: entry[2], headers: entry[3] || {})
          when Hash
            Entry.new(
              entry[:name] || entry['name'],
              entry[:value] || entry['value'],
              length: entry[:length] || entry['length'],
              headers: entry[:headers] || entry['headers'] || {},
              filename: entry[:filename] || entry['filename'],
              content_type: entry[:content_type] || entry['content_type']
            )
          else
            raise UseEntryError.new("cannot interpret #{entry.inspect} as a batch entry", @batch)
          end
        end
      end

      def capacity_infeasible?
        return false unless @max_bytes

        # Compute part sizes without building whole bodies; this also avoids
        # re-reading a spooled file.
        @entries.each_with_index.any? do |entry, index|
          @boundaries.none? do |boundary|
            next false unless entry_valid?(entry, boundary)

            size = entry.build_part(boundary).length +
                   Parts::EpiloguePart.new(boundary).length

            size <= @max_bytes
          end
        end
      end

      def cleanup
        @entries.each(&:close)
      end

      def best_plans
        n = @entries.size
        return [] if n.zero?

        # Without a capacity limit there is exactly one volume for the whole
        # batch.  Compare all approved boundaries that work for every entry,
        # then prefer the smallest body and the earliest approval.
        if @max_bytes.nil?
          best = nil

          @boundaries.each_with_index do |boundary, boundary_index|
            next unless entries_valid?(0, n - 1, boundary)

            size = build_body(0, n - 1, boundary).bytesize
            candidate = [1, size, [boundary_index], [[0, n - 1, boundary, size]]]

            if best.nil? || better_plan?(candidate, best)
              best = candidate
            end
          end

          return best ? best[3] : nil
        end

        # With a capacity limit, each adjacent volume may use its own approved
        # boundary, but every boundary must independently work for every entry
        # in that volume.  Plan the whole batch as a shortest path.
        plan_with_segments
      end

      def plan_with_segments
        n = @entries.size

        # best[index] = [volume_count, total_bytes, boundary_indices, segments]
        best = Array.new(n + 1)
        best[n] = [0, 0, [], []]

        (n - 1).downto(0) do |first|
          candidate = nil

          (first...n).each do |last|
            @boundaries.each_with_index do |boundary, boundary_index|
              next unless entries_valid?(first, last, boundary)

              size = build_size(first, last, boundary)
              next if size > @max_bytes

              suffix = best[last + 1]
              next unless suffix

              plan = [
                suffix[0] + 1,
                suffix[1] + size,
                [boundary_index] + suffix[2],
                [[first, last, boundary, size]] + suffix[3]
              ]

              if candidate.nil? || better_plan?(plan, candidate)
                candidate = plan
              end
            end
          end

          best[first] = candidate
        end

        plan = best[0]
        return nil unless plan
        plan[3]
      end

      def build_size(first, last, boundary)
        (first..last).inject(Parts::EpiloguePart.new(boundary).length) do |sum, index|
          sum + @entries[index].build_part(boundary).length
        end
      end

      def better_plan?(left, right)
        return true if left[0] < right[0]
        return false if left[0] > right[0]
        return true if left[1] < right[1]
        return false if left[1] > right[1]

        (left[2] <=> right[2]) == -1
      end

      def build_body(first, last, boundary)
        parts = @entries[first..last].map do |entry|
          entry.build_part(boundary)
        end
        parts << Parts::EpiloguePart.new(boundary)

        body = String.new
        body.b
        parts.each {|part| body << part.to_io.read.b }
        body
      end

      def entries_valid?(first, last, boundary)
        @entries[first..last].all? {|entry| entry_valid?(entry, boundary) }
      end
      def entry_valid?(entry, boundary)
        entry.file? ? !file_conflicts?(entry, boundary) : !field_conflicts?(entry.value, boundary)
      end

      def field_conflicts?(value, boundary)
        # ParamPart also appends one CRLF after the value.  Check the body as
        # the receiver sees it: a delimiter at the start or after CRLF, followed
        # by CRLF or "--".
        conflict_scan(value.b + "\r\n".b, boundary)
      end

      def file_conflicts?(entry, boundary)
        spool = entry.spool
        return true if spool.nil?

        bytes = spool.read
        spool.rewind

        # FilePart always appends one CRLF.  The receiving device sees it as
        # part of the body for delimiter recognition.
        scan = bytes + "\r\n".b
        conflict_scan(scan, boundary)
      end

      def conflict_scan(bytes, boundary)
        marker = "--#{boundary}".b
        index = 0

        while index <= bytes.bytesize
          position = bytes.index(marker, index)
          break unless position

          at_start = position.zero?
          after_crlf = position >= 2 && bytes.byteslice(position - 2, 2) == "\r\n"

          if at_start || after_crlf
            follower = bytes.byteslice(position + marker.bytesize, 2)
            return true if follower == "\r\n" || follower == "--"
          end

          index = position + 1
        end

        false
      end
    end
  end
end
