require "digest"

module Archive
  #
  # Read-only delivery of USTAR volumes.
  #
  # Members are identified by [volume, occurrence].  An occurrence is the
  # 1-based position of a member in its volume, including zero-byte and
  # failed members.  Names and declared lengths are never used to identify a
  # member, to approve a reclaim, or to replace a failed member.
  #
  # Delivery::CheckedRead streams the current member through
  # Archive::C.archive_read_data in caller-sized chunks.  A member becomes a
  # receipt only when archive_read_data reaches a normal end-of-member code,
  # exactly the signed declared size was received, and the rolling digest
  # covers every received byte.  A trailing negative code after the declared
  # length is still a failure.
  #
  module Delivery
    DEFAULT_CHUNK_SIZE = 32 * 1024

    #
    # One result per read: a Receipt for a completed member, a Rejected for
    # an incomplete or failed one.  Both keep the original identity and the
    # bytes observed.
    #
    class Result
      attr_reader :volume, :occurrence, :origin_volume, :origin_occurrence,
                  :pathname, :declared_size, :bytes_read, :digest, :error,
                  :source_volume, :source_occurrence

      def initialize(volume:, occurrence:, pathname:, declared_size:,
                     bytes_read:, digest:, error: nil,
                     source_volume: nil, source_occurrence: nil)
        @volume = @origin_volume = volume
        @occurrence = @origin_occurrence = occurrence
        @pathname = pathname
        @declared_size = declared_size
        @bytes_read = bytes_read
        @digest = digest
        @error = error
        @source_volume = source_volume
        @source_occurrence = source_occurrence
      end

      def identity
        [volume, occurrence]
      end

      alias received_bytes bytes_read
      alias byte_count bytes_read
      alias actual_bytes bytes_read
      alias member_occurrence occurrence
      alias occurrence_number occurrence
      alias ord occurrence
      alias original_volume volume
      alias original_occurrence occurrence
      alias header_length declared_size
      alias declared_bytes declared_size

      def size
        declared_size
      end

      def checksum
        digest
      end

      def recovered?
        !source_volume.nil? && [source_volume, source_occurrence] != identity
      end
    end

    class Receipt < Result
      def complete?
        true
      end

      def failed?
        false
      end

      def digest
        @digest
      end
    end

    class Rejected < Result
      def complete?
        false
      end

      def failed?
        true
      end

      attr_reader :error

      def digest
        nil
      end
    end

    #
    # A position in a volume.
    #
    Target = Struct.new(:volume, :occurrence, keyword_init: true) do
      def identity
        [volume, occurrence]
      end

      def to_a
        [volume, occurrence]
      end
    end

    Reclaim = Struct.new(:volume, :occurrence, :mirror_volume, :mirror_occurrence, keyword_init: true) do
      def identity
        [volume, occurrence]
      end

      def source
        [mirror_volume, mirror_occurrence]
      end
    end

    #
    # Explicit approval table.  Entries are Reclaim values or hashes/arrays
    # with volume, occurrence, mirror_volume, and mirror_occurrence.  Lookup
    # is exact on the original identity; it never falls back to a pathname or
    # a header length.
    #
    class Approvals
      def initialize(entries = [])
        @entries = {}
        case entries
        when nil
          nil
        when Approvals
          entries.each { |key, source| @entries[key] = source }
        when Hash
          if approval_hash?(entries)
            add(entries)
          else
            entries.each do |volume, occurrences|
              if occurrences.is_a?(Hash)
                occurrences.each do |occurrence, source|
                  add_pair(volume, occurrence, *normalize_source(source))
                end
              else
                add_pair(volume, nil, *normalize_source(occurrences))
              end
            end
          end
        else
          entries.each { |entry| add(entry) }
        end
      end

      def self.from(entries)
        new(entries)
      end

      def add(entry)
        raise ArgumentError, "Expected Delivery::Reclaim, Target, Hash, or Array" unless entry.is_a?(Reclaim) || entry.is_a?(Target) || entry.is_a?(Hash) || entry.is_a?(Array)

        reclaim = normalize(entry)
        add_pair(reclaim.volume, reclaim.occurrence, reclaim.mirror_volume, reclaim.mirror_occurrence)
        self
      end

      def [](volume, occurrence)
        @entries[[volume, occurrence]]
      end

      def include?(volume, occurrence)
        @entries.key?([volume, occurrence])
      end

      def each(&block)
        @entries.each(&block)
      end

      def to_a
        @entries.map do |(volume, occurrence), (mirror_volume, mirror_occurrence)|
          Reclaim.new(volume: volume, occurrence: occurrence,
                      mirror_volume: mirror_volume, mirror_occurrence: mirror_occurrence)
        end
      end

      def to_h
        @entries.dup
      end

      private

      def approval_hash?(entry)
        keys = entry.keys.map(&:to_s)
        (keys & %w[volume old_volume]).any? || (keys & %w[occurrence old_occurrence]).any?
      end

      def add_pair(volume, occurrence, mirror_volume, mirror_occurrence)
        raise ArgumentError, "Expected old volume identifier" if volume.nil?

        occurrence = occurrence.to_i if occurrence.is_a?(String) && occurrence.match?(/\A\d+\z/)
        raise ArgumentError, "Expected old occurrence number" unless occurrence.is_a?(Integer) && occurrence >= 0

        mirror_occurrence = mirror_occurrence.to_i if mirror_occurrence.is_a?(String) && mirror_occurrence.match?(/\A\d+\z/)
        raise ArgumentError, "Expected mirror volume identifier" if mirror_volume.nil?
        raise ArgumentError, "Expected mirror occurrence number" unless mirror_occurrence.is_a?(Integer) && mirror_occurrence >= 0

        @entries[[volume, occurrence]] = [mirror_volume, mirror_occurrence]
      end

      def normalize_source(source)
        case source
        when Target
          [source.volume, source.occurrence]
        when Array
          raise ArgumentError, "Expected [mirror_volume, mirror_occurrence]" unless source.size == 2

          source
        when Hash
          [source[:mirror_volume] || source["mirror_volume"] || source[:volume] || source["volume"],
           source[:mirror_occurrence] || source["mirror_occurrence"] || source[:occurrence] || source["occurrence"]]
        when String
          # "M:2" or "M/2"
          volume, occurrence = source.split(/[:#\/]/, 2)
          [volume, occurrence]
        else
          raise ArgumentError, "Expected mirror volume and occurrence"
        end
      end

      def normalize(entry)
        return Reclaim.new(volume: entry.volume, occurrence: entry.occurrence,
                           mirror_volume: entry.volume, mirror_occurrence: entry.occurrence) if entry.is_a?(Target)
        return entry if entry.is_a?(Reclaim)

        if entry.is_a?(Array)
          raise ArgumentError, "Expected [volume, occurrence, mirror_volume, mirror_occurrence]" unless entry.size == 4

          return Reclaim.new(volume: entry[0], occurrence: entry[1],
                             mirror_volume: entry[2], mirror_occurrence: entry[3])
        end

        Reclaim.new(
          volume: entry[:volume] || entry["volume"] || entry[:old_volume] || entry["old_volume"],
          occurrence: entry[:occurrence] || entry["occurrence"] || entry[:old_occurrence] || entry["old_occurrence"],
          mirror_volume: entry[:mirror_volume] || entry["mirror_volume"] || entry[:source_volume] || entry["source_volume"],
          mirror_occurrence: entry[:mirror_occurrence] || entry["mirror_occurrence"] || entry[:source_occurrence] || entry["source_occurrence"]
        )
      end
    end

    #
    # Stream one member from a Reader.  The block receives each chunk and
    # may land it.  No whole-member string is built internally.
    #
    class CheckedRead
      def initialize(reader, chunk_size: DEFAULT_CHUNK_SIZE)
        unless chunk_size.is_a?(Integer) && chunk_size > 0
          raise ArgumentError, "Chunk size must be > 0 (was: #{chunk_size.inspect})"
        end

        @reader = reader
        @chunk_size = chunk_size
      end

      attr_reader :chunk_size

      def call(entry, volume:, occurrence:, expected_digest: nil, &block)
        declared = entry.size
        digest = Digest::SHA256.new
        bytes = 0
        error = nil
        complete = false

        if declared.nil? || declared.negative?
          error = DeliveryError.new("member #{entry.pathname.inspect} has an invalid signed length #{declared.inspect}")
        else
          buffer = FFI::MemoryPointer.new(@chunk_size)
          code = nil
          while (code = C.archive_read_data(@reader.send(:archive), buffer, @chunk_size))&.positive?
            chunk = buffer.get_bytes(0, code)
            digest.update(chunk)
            bytes += code
            block&.call(chunk)
          end

          case code
          when C::EOF, 0
            complete = true
          else
            error = read_error(code)
          end
        end

        finished = complete && bytes == declared
        computed_digest = finished ? digest.hexdigest : nil
        if finished && expected_digest && expected_digest != computed_digest
          finished = false
          error = DeliveryError.new("member #{entry.pathname.inspect} digest #{computed_digest.inspect} did not match #{expected_digest.inspect}")
        end
        unless finished
          error ||= DeliveryError.new("member #{entry.pathname.inspect} ended after #{bytes} of #{declared} bytes")
        end

        klass = finished ? Receipt : Rejected
        result = klass.new(
          volume: volume,
          occurrence: occurrence,
          pathname: entry.pathname,
          declared_size: declared,
          bytes_read: bytes,
          digest: finished ? computed_digest : nil,
          error: error,
          source_volume: volume,
          source_occurrence: occurrence
        )
        if error
          error.event = result
        end
        result
      end

      private

      def read_error(code)
        message = @reader.error_string
        message = "archive_read_data returned #{code}" if message.nil? || message.empty?
        DeliveryError.new(message, code: code)
      end
    end

    #
    # Delivery ledger.  One ledger keeps the delivery state for a batch of
    # volumes.  Successful deliveries are published as receipts and keyed by
    # [volume, occurrence].  A repeated delivery or reclaim of that identity
    # returns the same receipt and does not read or publish again.
    #
    class Ledger
      attr_reader :approvals, :receipts, :events, :failures

      def initialize(approvals: Approvals.new, chunk_size: DEFAULT_CHUNK_SIZE, **options)
        approvals ||= options[:approval_table] || options[:approved] || Approvals.new
        @approvals = approvals.is_a?(Approvals) ? approvals : Approvals.new(approvals)
        @chunk_size = chunk_size
        @receipts = {}
        @events = []
        @failures = []
        @failures_by_identity = {}
        @occurrences = Hash.new(0)
      end

      #
      # Deliver the next member of a reader for a volume.  Returns a Receipt
      # on success and a Rejected result carrying the failure details otherwise.  Any
      # already delivered members and earlier receipts remain untouched.
      #
      def deliver(reader, volume:, occurrence: nil, entry: nil, chunk_size: nil,
                  expected_digest: nil, &block)
        if occurrence
          existing = receipt_or_inflight(volume, occurrence)
          return existing if existing

          status = occurrence_status(volume, occurrence)
          return status if status
        end

        entry ||= reader.next_header
        return missing_member(volume, occurrence) unless entry

        occurrence = reserve(volume, occurrence)
        existing = receipt_or_inflight(volume, occurrence)
        return existing if existing

        consume(reader, entry, volume: volume, occurrence: occurrence,
                chunk_size: chunk_size || @chunk_size, publish: true,
                expected_digest: expected_digest, &block)
      end
      alias read deliver

      def deliver!(reader, **options, &block)
        result = deliver(reader, **options, &block)
        raise result.error if result.respond_to?(:failed?) && result.failed?

        result
      end

      #
      # Deliver an already-positioned member (for example the entry returned
      # by Reader#next_header).  The occurrence must be supplied because no
      # previous reader position is being consumed here.
      #
      def consume_current(reader, entry, volume:, occurrence: nil, chunk_size: nil,
                          publish: true, expected_digest: nil, &block)
        if occurrence
          existing = receipt_or_inflight(volume, occurrence)
          return existing if existing
        end

        actual = reserve(volume, occurrence)
        existing = receipt_or_inflight(volume, actual)
        return existing if existing

        consume(reader, entry, volume: volume, occurrence: actual,
                chunk_size: chunk_size || @chunk_size, publish: publish,
                expected_digest: expected_digest, &block)
      end

      #
      # Deliver every remaining normal member of a reader as its own
      # occurrence.  A failed member keeps its occurrence and the walk
      # continues; later same-name members are never substitutes.
      #
      def deliver_all(reader, volume:, chunk_size: nil, raise_on_error: false,
                      expected_digest: nil, &block)
        results = []
        while (entry = reader.next_header)
          occurrence = reserve(volume, nil)
          result = consume(reader, entry, volume: volume, occurrence: occurrence,
                           chunk_size: chunk_size || @chunk_size, publish: true,
                           expected_digest: expected_digest, &block)
          results << result
          raise result.error if raise_on_error && result.respond_to?(:failed?) && result.failed?
        end
        results
      end

      #
      # Reclaim an original occurrence from an explicitly approved mirror
      # occurrence.  The approval key is exactly [volume, occurrence]; the
      # mirror is selected by its 1-based occurrence in the mirror volume.
      #
      # If the same original occurrence was already delivered (or is being
      # delivered right now), the existing receipt is returned without
      # reading or publishing the mirror member again.
      #
      alias deliver_member deliver
      alias accept deliver

      def reclaim(reader, reclaim = nil, volume: nil, occurrence: nil,
                  mirror_volume: nil, mirror_occurrence: nil,
                  old_volume: nil, old_occurrence: nil,
                  entry: nil, positioned: false, chunk_size: nil,
                  expected_digest: nil, &block)
        reclaim ||= Reclaim.new(volume: volume || old_volume,
                                occurrence: occurrence || old_occurrence,
                                mirror_volume: mirror_volume,
                                mirror_occurrence: mirror_occurrence)
        reclaim = normalize(reclaim)

        approval = @approvals[reclaim.volume, reclaim.occurrence]
        unless approval == [reclaim.mirror_volume, reclaim.mirror_occurrence]
          raise UnapprovedReclaim, "No approval for #{reclaim.identity.inspect} from #{reclaim.source.inspect}"
        end

        existing = receipt_or_inflight(reclaim.volume, reclaim.occurrence)
        return existing if existing

        entry ||= if positioned
                    reader.next_header
                  elsif reclaim.mirror_occurrence == 1
                    reader.next_header
                  else
                    advance_to(reader, reclaim.mirror_occurrence)
                  end
        return missing_member(reclaim.mirror_volume, reclaim.mirror_occurrence) unless entry

        consume(reader, entry,
                volume: reclaim.mirror_volume,
                occurrence: reclaim.mirror_occurrence,
                chunk_size: chunk_size || @chunk_size,
                publish: false,
                original: reclaim,
                expected_digest: expected_digest,
                &block)
      end

      def reclaim!(reader, reclaim = nil, **options, &block)
        result = reclaim(reader, reclaim, **options, &block)
        raise result.error if result.respond_to?(:failed?) && result.failed?

        result
      end

      def receipt(volume, occurrence)
        @receipts[[volume, occurrence]]
      end

      #
      # Reserve and return the next 1-based occurrence for a volume.
      #
      def next_occurrence_for(volume)
        reserve(volume, nil)
      end

      def delivered?(volume, occurrence)
        @receipts.key?([volume, occurrence])
      end

      def receipt_for(volume, occurrence)
        receipt(volume, occurrence)
      end

      private

      def normalize(reclaim)
        return reclaim if reclaim.is_a?(Reclaim)
        return Reclaim.new(volume: reclaim.volume, occurrence: reclaim.occurrence) if reclaim.is_a?(Target)

        if reclaim.is_a?(Array)
          raise ArgumentError, "Expected [volume, occurrence, mirror_volume, mirror_occurrence]" unless reclaim.size == 4

          return Reclaim.new(volume: reclaim[0], occurrence: reclaim[1],
                             mirror_volume: reclaim[2], mirror_occurrence: reclaim[3])
        end

        if reclaim.is_a?(Hash)
          return Reclaim.new(
            volume: reclaim[:volume] || reclaim["volume"],
            occurrence: reclaim[:occurrence] || reclaim["occurrence"],
            mirror_volume: reclaim[:mirror_volume] || reclaim["mirror_volume"],
            mirror_occurrence: reclaim[:mirror_occurrence] || reclaim["mirror_occurrence"]
          )
        end

        raise ArgumentError, "Expected Delivery::Reclaim, Hash, or Array"
      end

      def reserve(volume, occurrence)
        if occurrence
          raise ArgumentError, "Occurrence must be a positive Integer" unless occurrence.is_a?(Integer) && occurrence > 0

          @occurrences[volume] += 1 if @occurrences[volume] < occurrence
          return occurrence
        end

        @occurrences[volume] += 1
      end

      def receipt_or_inflight(volume, occurrence)
        @receipts[[volume, occurrence]] || @failures_by_identity[[volume, occurrence]]
      end

      def occurrence_status(volume, occurrence)
        @receipts[[volume, occurrence]] || @failures_by_identity[[volume, occurrence]]
      end

      def consume(reader, entry, volume:, occurrence:, chunk_size:, publish:,
                  original: nil, expected_digest: nil, &block)
        result = CheckedRead.new(reader, chunk_size: chunk_size)
          .call(entry, volume: volume, occurrence: occurrence,
                expected_digest: expected_digest, &block)
        @events << result

        if original && result.complete?
          result = Receipt.new(
            volume: original.volume,
            occurrence: original.occurrence,
            pathname: result.pathname,
            declared_size: result.declared_size,
            bytes_read: result.bytes_read,
            digest: result.digest,
            source_volume: volume,
            source_occurrence: occurrence
          )
        end

        if result.complete?
          @receipts[result.identity] = result if publish
          @receipts[original.identity] = result if original
          result
        else
          @failures << result
          unless original
            @failures_by_identity[result.identity] = result
          end
          result
        end
      end

      # Position a fresh reader at a 1-based mirror occurrence, reading the
      # skipped members fully so their data cannot be mistaken for the target.
      def advance_to(reader, target)
        index = 0
        while (entry = reader.next_header)
          index += 1
          if index == target
            return entry
          end
          drain(reader)
        end
        nil
      end

      def drain(reader)
        buffer = FFI::MemoryPointer.new(@chunk_size)
        nil while C.archive_read_data(reader.send(:archive), buffer, @chunk_size)&.positive?
      end

      def missing_member(volume, occurrence)
        error = DeliveryError.new("No archive member available at #{[volume, occurrence].inspect}")
        result = Rejected.new(
          volume: volume,
          occurrence: occurrence,
          pathname: nil,
          declared_size: nil,
          bytes_read: 0,
          digest: nil,
          error: error
        )
        error.event = result
        @events << result
        @failures << result
        result
      end
    end

    #
    # A local file plus its volume identifier.  The identifier is supplied by
    # the batch, not inferred from a basename.
    #
    class Volume
      attr_reader :id, :path

      def initialize(id, path)
        @id = id
        @path = path
      end

      def open(command = nil, strip_components: 0, &block)
        Reader.open_filename(@path, command, strip_components: strip_components, &block)
      end
    end

    #
    # Error raised by #deliver! and #reclaim!, and used as the error value on
    # failed results.  It carries the failed identity, byte count, low-level
    # code, and the underlying Archive::Error message.
    #
    class DeliveryError < Archive::Error
      attr_reader :code
      attr_accessor :event

      def initialize(message, code: nil, event: nil)
        @code = code
        @event = event
        super(message)
      end

      def volume
        @event&.volume
      end

      def occurrence
        @event&.occurrence
      end

      def bytes_read
        @event&.bytes_read
      end
      alias received_bytes bytes_read
      alias byte_count bytes_read
      alias got_bytes bytes_read

      def original_volume
        volume
      end
      alias failed_volume volume

      def member_occurrence
        occurrence
      end
      alias failed_occurrence occurrence
      alias occurrence_number occurrence
      alias errno code

      def to_event
        @event
      end
      alias event_details to_event
    end

    class UnapprovedReclaim < DeliveryError; end
  end

  DeliveryLedger = Delivery::Ledger
  DeliveryReceipt = Delivery::Receipt
  DeliveryApprovals = Delivery::Approvals
  DeliveryError = Delivery::DeliveryError
end
