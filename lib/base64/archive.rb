# frozen_string_literal: true

require "set"

module Base64
  # \Class \Base64::Archive keeps a retained Base64 volume (the "original
  # volume") together with its correction history.
  #
  # An archive supports two readers:
  #
  # - The <em>old reader</em> opens the retained volume exactly as it is
  #   laid out: spaces and newlines are handled per the original layout and,
  #   when the last group is not padded out, the already-formed bytes are
  #   still read back.  This is Base64.decode64.
  # - The <em>new reader</em> receives the whole item in transit: the
  #   transmission never has line folds and must be standard Base64 with no
  #   whitespace and complete tail padding.  This is Base64.strict_decode64
  #   over #transmission.
  #
  # Fragments of the volume can be signed (#sign).  Each signature records
  # the physical character range it covers, the reader whose rules interpret
  # it, and the bytes that were confirmed when it was signed.  Old-reader
  # fragments receive their content by the original physical character
  # range; new-reader fragments must be strict Base64.
  #
  # A correction round (#correct) carries the bytes to be corrected, the
  # original positions that may be changed, the line-fold permission, and
  # the read values expected for the still-valid fragments.  Every fragment
  # still receives its content by its original physical start and end, and
  # every signature that has not been revoked in the round must keep the
  # bytes it originally confirmed.  When several outputs are legal, the
  # correction changes as few permitted physical positions as possible.
  #
  # Each successful round returns a receipt tracing every actual change and
  # every affected signature back to its original position.  A new version
  # may be published (#publish) only when both readers read the whole item
  # back identically; published versions and the current volume can be
  # reopened independently.  When no common product exists, the correction
  # fails, the original volume stays queryable, and #conflict reports the
  # valid signatures that caused the conflict together with the exact
  # read-back differences.
  #
  # Example:
  #
  #   archive = Base64::Archive.new("TWFu\nTWFu\n")
  #   signature = archive.sign(5...9, reader: :new)   # confirms "Man"
  #   receipt = archive.correct({1 => "e"}, permits: [0, 1, 2, 3])
  #   receipt.changes.map(&:position)                 # => [2]
  #   archive.text                                    # => "TWVu\nTWFu\n"
  #   archive.publish if archive.consistent?
  #
  class Archive
    # Raised when a volume may not be published because the two readers do
    # not read the whole item back identically.
    class Error < StandardError; end

    # A single physical character change applied by a correction round.
    # +round+ is the 1-based correction round, +position+ the original
    # physical character position, and +from+/+to+ the previous and new
    # characters.
    Change = Struct.new(:round, :position, :from, :to)

    # The exact read-back difference of one signature: the +expected+
    # confirmed bytes, the bytes +actual+ly read back, and the first
    # differing byte +offset+ (+nil+ when one is a prefix of the other or
    # the fragment cannot be read at all).
    Difference = Struct.new(:signature_id, :expected, :actual, :offset)

    # A signed fragment of the volume.
    class Signature
      # The signature identifier.
      attr_reader :id
      # The original physical character range (exclusive end).
      attr_reader :range
      # The reader interpreting the fragment: +:old+ or +:new+.
      attr_reader :reader
      # The bytes confirmed when the fragment was signed.
      attr_reader :bytes

      def initialize(id:, range:, reader:, bytes:) # :nodoc:
        @id = id
        @range = range
        @reader = reader
        @bytes = bytes.dup.freeze
        @revoked = false
      end

      # Whether this signature has been revoked by a correction round.
      def revoked?
        @revoked
      end

      def revoke! # :nodoc:
        @revoked = true
      end
    end

    # The formal receipt of one successful correction round.
    class Receipt
      # The 1-based correction round.
      attr_reader :round
      # Every actual change, traced back to its original position
      # (Array of Change).
      attr_reader :changes
      # Ids of the still-valid signatures whose original ranges are
      # affected by the changes.
      attr_reader :affected_signatures
      # Ids of the signatures revoked in this round.
      attr_reader :revoked

      def initialize(round:, changes:, affected_signatures:, revoked:) # :nodoc:
        @round = round
        @changes = changes.freeze
        @affected_signatures = affected_signatures.freeze
        @revoked = revoked.freeze
      end

      # The original physical positions changed in this round.
      def positions
        @changes.map(&:position)
      end
    end

    # The report left behind when a correction round finds no common
    # product.  The original volume and the current text remain unchanged
    # and queryable.
    class ConflictReport
      # A human-readable description of the conflict.
      attr_reader :message
      # Ids of the valid signatures that caused the conflict.
      attr_reader :signatures
      # The exact read-back differences (Array of Difference).
      attr_reader :differences
      # Original physical positions that required a change which the
      # round's permits did not allow.
      attr_reader :positions

      def initialize(message:, signatures: [], differences: [], positions: []) # :nodoc:
        @message = message
        @signatures = signatures.freeze
        @differences = differences.freeze
        @positions = positions.freeze
      end
    end

    # Internal control-flow exception carrying a ConflictReport.
    class ConflictError < StandardError # :nodoc:
      attr_reader :report

      def initialize(report)
        @report = report
        super(report.message)
      end
    end

    # A published, immutable volume that can be reopened independently of
    # the current volume.
    class Version
      # The 1-based version identifier.
      attr_reader :id
      # The published volume text.
      attr_reader :text
      # The signatures valid when this version was published (the signed
      # scope at that time).
      attr_reader :signatures
      # The correction receipts recorded up to this version.
      attr_reader :receipts

      def initialize(id:, text:, signatures:, receipts:) # :nodoc:
        @id = id
        @text = text.dup.freeze
        @signatures = signatures
        @receipts = receipts
      end

      # The whole-item transmission content: the volume without any line
      # folds or other whitespace.
      def transmission
        @text.delete(WHITESPACE)
      end

      # Reads the published volume back with the old reader, either as a
      # whole or over an original physical character range.
      def read_old(range = nil)
        range ? Base64.decode64(@text[range]) : Base64.decode64(@text)
      end

      # Reads the published volume back with the new reader.
      def read_new
        Base64.strict_decode64(transmission)
      end

      # Whether both readers read this version back identically.
      def consistent?
        read_new == read_old
      rescue ArgumentError
        false
      end

      # The signature with the given id as known at publish time, or +nil+.
      def signature(id)
        @signatures.find { |signature| signature.id == id }
      end

      # Whether the given signature (id or Signature) still reads its
      # confirmed bytes back from this version.
      def verify(id_or_signature)
        signature = id_or_signature.is_a?(Signature) ? id_or_signature : signature(id_or_signature)
        raise ArgumentError, "unknown signature" unless signature
        Archive.signature_reads?(@text, signature)
      end
    end

    # The 64-character Base64 alphabet.
    ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/".freeze
    # The whitespace characters handled per the original layout.
    WHITESPACE = " \t\r\n"
    # The padding character.
    PAD = "="

    SEXTET = ALPHABET.each_char.with_index.to_h.freeze # :nodoc:

    # The retained original volume; always queryable, even after a failed
    # correction.
    attr_reader :source
    # The current volume text.
    attr_reader :text
    # The receipts of all successful correction rounds.
    attr_reader :receipts
    # The ConflictReport of the last failed correction round, or +nil+.
    attr_reader :conflict
    # All published versions.
    attr_reader :versions

    # Retains +source+ as the original volume.  Spaces and newlines are
    # kept exactly as laid out.
    def initialize(source)
      @source = source.dup.freeze
      @text = source.dup
      @signatures = {}
      @next_signature_id = 1
      @receipts = []
      @versions = []
      @conflict = nil
    end

    # The whole-item transmission content of the current volume: no line
    # folds, no other whitespace.
    def transmission
      @text.delete(WHITESPACE)
    end

    # Reads the current volume back with the old reader, either as a whole
    # or over an original physical character range.
    def read_old(range = nil)
      range ? Base64.decode64(@text[normalize_range(range)]) : Base64.decode64(@text)
    end

    # Reads the current volume back with the new reader.  Raises
    # ArgumentError when the transmission is not standard Base64.
    def read_new
      Base64.strict_decode64(transmission)
    end

    # Whether both readers read the whole current volume back identically.
    def consistent?
      read_new == read_old
    rescue ArgumentError
      false
    end

    # Signs the fragment over the original physical character +range+.
    #
    # +reader+ is +:old+ or +:new+ and records which reader's rules
    # interpret the fragment.  +bytes+ records the confirmed read value; by
    # default the value read from the current volume right now.  +id+
    # defaults to an auto-assigned integer.
    #
    # Returns the Signature.
    def sign(range, reader: :old, bytes: nil, id: nil)
      range = normalize_range(range)
      unless %i[old new].include?(reader)
        raise ArgumentError, "reader must be :old or :new"
      end
      if bytes.nil?
        bytes = reader == :old ? Base64.decode64(@text[range]) : strict_fragment!(range)
      elsif !bytes.is_a?(String)
        raise ArgumentError, "confirmed bytes must be a String"
      end
      id = id.nil? ? allocate_signature_id : id
      if @signatures.key?(id)
        raise ArgumentError, "signature id #{id.inspect} is already in use"
      end
      signature = Signature.new(id: id, range: range, reader: reader, bytes: bytes)
      @signatures[id] = signature
      signature
    end

    # Revokes signatures immediately, outside a correction round.
    def revoke(*ids)
      ids.flatten.each do |id|
        fetch_signature(id).revoke!
      end
      self
    end

    # All signatures ever recorded, including revoked ones.
    def signatures
      @signatures.values
    end

    # The signatures that have not been revoked.
    def valid_signatures
      @signatures.values.reject(&:revoked?)
    end

    # The signature with the given id, or +nil+.
    def signature(id)
      @signatures[id]
    end

    # Whether the given signature (id or Signature) still reads its
    # confirmed bytes back from the current volume.
    def verify(id_or_signature)
      signature = resolve_signature(id_or_signature)
      Archive.signature_reads?(@text, signature)
    end

    # The bytes the given signature (id or Signature) actually reads back
    # from the current volume, or +nil+ when the fragment cannot be read
    # with the signature's reader.
    def readback(id_or_signature)
      signature = resolve_signature(id_or_signature)
      Archive.fragment_read(@text, signature)
    end

    # Runs one correction round.
    #
    # +edits+ pins the bytes to be corrected: a Hash or an Array of pairs
    # mapping a decoded byte offset to the required bytes at that offset.
    #
    # +permits+ lists the original physical positions (integers and/or
    # ranges) that this round may change; only these permits count.
    #
    # +fold+ grants the line-fold permission: trailing layout whitespace
    # may then be converted to padding so the tail becomes complete, when
    # the permitted positions allow it.
    #
    # +revoke+ lists signature ids the supervisor revokes in this round;
    # revoked signatures no longer constrain the correction.
    #
    # +expect+ optionally restates the read values last signed for the
    # valid fragments, as a Hash of signature id to expected bytes; a
    # mismatch raises ArgumentError.
    #
    # Returns the Receipt on success.  When no common product exists,
    # returns +nil+, leaves the volume unchanged, and stores a
    # ConflictReport in #conflict.
    def correct(edits = {}, permits: [], fold: false, revoke: [], expect: nil)
      round = @receipts.length + 1
      edit_runs = normalize_edits(edits)
      permit_set = normalize_permits(permits)
      check_expectations!(expect) if expect
      revoked_ids = normalize_revocations(revoke)

      current = @text
      decoded = Base64.decode64(current)
      required = decoded.dup
      edit_runs.each do |(offset, bytes)|
        if offset.negative? || offset + bytes.bytesize > decoded.bytesize
          raise ArgumentError, "edit offset #{offset} is outside the decoded attachment"
        end
        required[offset, bytes.bytesize] = bytes
      end

      active = @signatures.values.reject { |s| s.revoked? || revoked_ids.include?(s.id) }

      decided = {}   # physical position => final character
      source_of = {} # physical position => signature id or :edit

      # New-reader fragments pin their exact canonical characters.
      active.each do |signature|
        next unless signature.reader == :new
        slice = current[signature.range]
        canonical = Base64.strict_encode64(signature.bytes)
        unless canonical.length == slice.length &&
               slice.each_char.all? { |ch| alphabet?(ch) || ch == PAD }
          conflict!("new-reader fragment of signature #{signature.id.inspect} " \
                    "cannot be satisfied within its original range",
                    signatures: [signature.id],
                    differences: [difference_for(signature, current)])
        end
        signature.range.each_with_index do |position, index|
          decide!(decided, source_of, current, position, canonical[index], signature.id)
        end
      end

      # Quanta covering the bytes to be corrected.
      live = live_alphabet_positions(current)
      edited_quanta = {}
      edit_runs.each do |(offset, bytes)|
        bytes.bytesize.times { |k| edited_quanta[(offset + k) / 3] = true }
      end
      edited_quanta.each_key do |quantum|
        positions = live[quantum * 4, 4]
        byte_count = positions.length >= 4 ? 3 : positions.length - 1
        required_bytes = required.byteslice(quantum * 3, byte_count) || +""
        solve_quantum(decided, source_of, current, positions, required_bytes, :edit)
      end

      # Old-reader fragments receive their content by original physical
      # range and must keep their confirmed bytes.
      active.each do |signature|
        next unless signature.reader == :old
        slice = current[signature.range]
        untouched = signature.range.none? { |position| decided.key?(position) }
        next if untouched && Base64.decode64(slice) == signature.bytes

        local_live = []
        slot = 0
        signature.range.each do |position|
          char = current[position]
          if alphabet?(char)
            local_live << position
            slot = (slot + 1) & 3
          elsif char == PAD && slot >= 2
            break
          end
        end
        remainder = local_live.length % 4
        local_length = local_live.length / 4 * 3 + (remainder.zero? ? 0 : remainder - 1)
        unless local_length == signature.bytes.bytesize
          conflict!("old-reader fragment of signature #{signature.id.inspect} " \
                    "cannot read its confirmed bytes within its original range",
                    signatures: [signature.id],
                    differences: [difference_for(signature, current)])
        end
        local_live.each_slice(4).with_index do |positions, quantum|
          byte_count = positions.length >= 4 ? 3 : positions.length - 1
          next if byte_count <= 0
          required_bytes = signature.bytes.byteslice(quantum * 3, byte_count)
          solve_quantum(decided, source_of, current, positions, required_bytes, signature.id)
        end
      end

      # Only permitted original positions may actually change.
      unpermitted = []
      decided.each do |position, char|
        next if current[position] == char
        next if permit_set.include?(position)
        unpermitted << [position, source_of[position]]
      end
      unless unpermitted.empty?
        origins = unpermitted.map(&:last).uniq - [:edit]
        conflict!("correction requires changing original positions " \
                  "#{unpermitted.map(&:first).sort.inspect} which this round does not permit",
                  signatures: origins,
                  differences: signature_differences(origins, current),
                  positions: unpermitted.map(&:first).sort)
      end

      candidate = current.dup
      decided.each do |position, char|
        candidate[position] = char unless current[position] == char
      end

      # With the line-fold permission, complete the tail padding when the
      # permitted trailing layout positions allow it.
      final = nil
      if fold
        completed = complete_tail_padding(candidate, permit_set)
        final = completed if completed && constraints_hold?(completed, edit_runs, active)
      end
      final ||= candidate if constraints_hold?(candidate, edit_runs, active)
      unless final
        failing = active.reject { |s| Archive.signature_reads?(candidate, s) }
        conflict!("correction cannot keep every valid signature's confirmed bytes",
                  signatures: failing.map(&:id),
                  differences: failing.map { |s| difference_for(s, candidate) })
      end

      changes = []
      final.each_char.with_index do |char, position|
        changes << Change.new(round, position, current[position], char) unless current[position] == char
      end
      changed_positions = changes.map(&:position).sort
      affected = active.select do |signature|
        index = changed_positions.bsearch_index { |p| p >= signature.range.begin }
        index && changed_positions[index] < signature.range.end
      end.map(&:id)

      revoked_ids.each { |id| @signatures[id].revoke! }
      @text = final
      receipt = Receipt.new(round: round, changes: changes,
                            affected_signatures: affected, revoked: revoked_ids)
      @receipts << receipt
      @conflict = nil
      receipt
    rescue ConflictError => error
      @conflict = error.report
      nil
    end

    # Publishes the current volume as a new immutable version.  Raises
    # Base64::Archive::Error unless both readers read the whole item back
    # identically.
    def publish
      unless consistent?
        raise Error, "the old and new readers do not read the whole item back " \
                     "identically; the volume may not be published"
      end
      version = Version.new(id: @versions.length + 1,
                            text: @text,
                            signatures: valid_signatures.map { |s| s.dup.freeze }.freeze,
                            receipts: @receipts.dup.freeze)
      @versions << version
      version
    end

    # Reopens a published version by id.
    def open(version_id)
      version = @versions.find { |v| v.id == version_id }
      raise ArgumentError, "unknown version #{version_id.inspect}" unless version
      version
    end

    # The correction receipts whose changes fall inside the given original
    # physical character range.
    def impact(range)
      range = normalize_range(range)
      @receipts.select do |receipt|
        receipt.changes.any? { |change| range.cover?(change.position) }
      end
    end

    # The correction receipts that affected the given signature.
    def impact_of(signature_id)
      @receipts.select { |receipt| receipt.affected_signatures.include?(signature_id) }
    end

    # Every change ever made at the given original physical position.
    def changes_at(position)
      @receipts.flat_map do |receipt|
        receipt.changes.select { |change| change.position == position }
      end
    end

    # Reads a signed fragment of +text+ per its recorded reader; returns
    # the bytes read, or +nil+ when the new reader cannot read it.
    def self.fragment_read(text, signature)
      slice = text[signature.range]
      case signature.reader
      when :old
        Base64.decode64(slice)
      when :new
        begin
          Base64.strict_decode64(slice)
        rescue ArgumentError
          nil
        end
      end
    end

    # Whether +signature+ reads its confirmed bytes back from +text+.
    def self.signature_reads?(text, signature)
      fragment_read(text, signature) == signature.bytes
    end

    private

    def alphabet?(char)
      SEXTET.key?(char)
    end

    def whitespace?(char)
      WHITESPACE.include?(char)
    end

    def strict_fragment!(range)
      Base64.strict_decode64(@text[range])
    rescue ArgumentError
      raise ArgumentError, "new-reader fragment over #{range} is not standard Base64"
    end

    def allocate_signature_id
      id = @next_signature_id
      @next_signature_id += 1
      id
    end

    def fetch_signature(id)
      signature = @signatures[id]
      raise ArgumentError, "unknown signature #{id.inspect}" unless signature
      signature
    end

    def resolve_signature(id_or_signature)
      id_or_signature.is_a?(Signature) ? id_or_signature : fetch_signature(id_or_signature)
    end

    def normalize_range(range)
      unless range.is_a?(Range) && range.begin.is_a?(Integer) && range.end.is_a?(Integer)
        raise ArgumentError, "range must have integer beginning and end"
      end
      first = range.begin
      last = range.exclude_end? ? range.end : range.end + 1
      if first.negative? || last < first || last > @text.length
        raise ArgumentError, "range #{range} is outside the volume"
      end
      first...last
    end

    def normalize_edits(edits)
      pins = {}
      edits.to_a.each do |(offset, bytes)|
        unless offset.is_a?(Integer)
          raise ArgumentError, "edit offset must be an Integer"
        end
        unless bytes.is_a?(String)
          raise ArgumentError, "edit bytes must be a String"
        end
        bytes.b.bytes.each_with_index do |byte, k|
          if pins.key?(offset + k) && pins[offset + k] != byte
            raise ArgumentError, "conflicting bytes to correct at decoded offset #{offset + k}"
          end
          pins[offset + k] = byte
        end
      end
      runs = []
      pins.keys.sort.each do |offset|
        if runs.any? && runs.last[0] + runs.last[1].bytesize == offset
          runs.last[1] << pins[offset]
        else
          runs << [offset, pins[offset].chr(Encoding::BINARY)]
        end
      end
      runs
    end

    def normalize_permits(permits)
      set = Set.new
      permits.each do |permit|
        case permit
        when Integer
          set << permit
        when Range
          raise ArgumentError, "permit range must have both ends" unless permit.begin && permit.end
          last = permit.exclude_end? ? permit.end - 1 : permit.end
          (permit.begin..last).each { |position| set << position }
        else
          raise ArgumentError, "permits must be positions or ranges"
        end
      end
      set.each do |position|
        if position.negative? || position >= @text.length
          raise ArgumentError, "permit position #{position} is outside the volume"
        end
      end
      set
    end

    def normalize_revocations(revoke)
      ids = Array(revoke).flatten
      ids.each { |id| fetch_signature(id) }
      ids
    end

    def check_expectations!(expect)
      expect.each do |id, bytes|
        signature = fetch_signature(id)
        unless signature.bytes == bytes
          raise ArgumentError, "ticket expectation for signature #{id.inspect} " \
                               "does not match its confirmed read value"
        end
      end
    end

    # Positions of the alphabet characters the old reader actually forms
    # bytes from: whitespace and stray characters are skipped, and a
    # padding character landing in the third or fourth slot of a group
    # ends the formed content.
    def live_alphabet_positions(text)
      positions = []
      slot = 0
      text.each_char.with_index do |char, index|
        if alphabet?(char)
          positions << index
          slot = (slot + 1) & 3
        elsif char == PAD && slot >= 2
          break
        end
      end
      positions
    end

    def decide!(decided, source_of, current, position, char, origin)
      if decided.key?(position)
        unless decided[position] == char
          origins = [source_of[position], origin] - [:edit]
          conflict!("conflicting requirements at original position #{position}",
                    signatures: origins,
                    differences: signature_differences(origins, current),
                    positions: [position])
        end
        return
      end
      unless same_kind?(current[position], char)
        conflict!("correction would alter the layout kind of original position #{position}",
                  signatures: [origin] - [:edit],
                  differences: signature_differences([origin], current),
                  positions: [position])
      end
      decided[position] = char
      source_of[position] = origin
    end

    def same_kind?(char_a, char_b)
      kind_of(char_a) == kind_of(char_b)
    end

    def kind_of(char)
      if alphabet?(char)
        :alphabet
      elsif char == PAD
        :pad
      elsif whitespace?(char)
        :space
      else
        :junk
      end
    end

    # Assigns the characters of one quantum so it forms +required_bytes+,
    # keeping every current character whose relevant bits already match.
    def solve_quantum(decided, source_of, current, positions, required_bytes, origin)
      requirements = quantum_requirements(positions.length, required_bytes)
      positions.each_with_index do |position, index|
        need, mask = requirements[index]
        next if mask.zero?
        if decided.key?(position)
          fixed = decided[position]
          unless alphabet?(fixed) && (SEXTET[fixed] & mask) == need
            origins = [source_of[position], origin] - [:edit]
            conflict!("requirements at original position #{position} cannot be reconciled",
                      signatures: origins,
                      differences: signature_differences(origins, current),
                      positions: [position])
          end
          next
        end
        current_sextet = SEXTET[current[position]]
        if (current_sextet & mask) == need
          decided[position] = current[position]
          source_of[position] = origin
        else
          char = ALPHABET[need | (current_sextet & ~mask)]
          decide!(decided, source_of, current, position, char, origin)
        end
      end
    end

    # The relevant sextet bits each position of a quantum must carry to
    # form +required_bytes+, as [value, mask] pairs.
    def quantum_requirements(length, required_bytes)
      bytes = required_bytes.bytes
      case length
      when 4
        [[bytes[0] >> 2, 0x3F],
         [((bytes[0] & 0x03) << 4) | (bytes[1] >> 4), 0x3F],
         [((bytes[1] & 0x0F) << 2) | (bytes[2] >> 6), 0x3F],
         [bytes[2] & 0x3F, 0x3F]]
      when 3
        [[bytes[0] >> 2, 0x3F],
         [((bytes[0] & 0x03) << 4) | (bytes[1] >> 4), 0x3F],
         [(bytes[1] & 0x0F) << 2, 0x3C]]
      when 2
        [[bytes[0] >> 2, 0x3F],
         [(bytes[0] & 0x03) << 4, 0x30]]
      else
        [[0, 0x00]]
      end
    end

    # Tries to complete the tail padding by converting trailing layout
    # whitespace into padding characters.  Returns the completed text, or
    # +nil+ when completion is impossible or unnecessary.
    def complete_tail_padding(text, permit_set)
      transmission = text.delete(WHITESPACE)
      begin
        Base64.strict_decode64(transmission)
        return nil
      rescue ArgumentError
        # maybe completable below
      end
      needed = (-transmission.length) % 4
      return nil if needed.zero?
      completed = transmission + PAD * needed
      return nil unless Base64.strict_decode64(completed) == Base64.decode64(text)

      last_content = text.rindex(/[^#{Regexp.escape(WHITESPACE)}]/)
      return nil unless last_content
      trailing = []
      text.each_char.with_index do |char, index|
        trailing << index if index > last_content && whitespace?(char)
      end
      return nil if trailing.length < needed
      positions = trailing.first(needed)
      return nil unless positions.all? { |position| permit_set.include?(position) }

      completed_text = text.dup
      positions.each { |position| completed_text[position] = PAD }
      completed_text
    rescue ArgumentError
      nil
    end

    # Whether +text+ applies every corrected byte and keeps every valid
    # signature's confirmed bytes.
    def constraints_hold?(text, edit_runs, active)
      decoded = Base64.decode64(text)
      edit_runs.all? { |(offset, bytes)| decoded.byteslice(offset, bytes.bytesize) == bytes } &&
        active.all? { |signature| Archive.signature_reads?(text, signature) }
    end

    def signature_differences(ids, text)
      ids.filter_map do |id|
        signature = @signatures[id]
        signature && difference_for(signature, text)
      end
    end

    def difference_for(signature, text)
      actual = Archive.fragment_read(text, signature)
      expected = signature.bytes
      offset = nil
      if actual
        limit = [expected.bytesize, actual.bytesize].min
        index = (0...limit).find { |i| expected.getbyte(i) != actual.getbyte(i) }
        offset = index || (expected.bytesize == actual.bytesize ? nil : limit)
      end
      Difference.new(signature.id, expected, actual, offset)
    end

    def conflict!(message, signatures: [], differences: [], positions: [])
      raise ConflictError, ConflictReport.new(message: message,
                                              signatures: signatures,
                                              differences: differences,
                                              positions: positions)
    end
  end
end
