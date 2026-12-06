# frozen_string_literal: true

require "digest"

# Minitar::ResumableReader is the resumable, chunk-fed reading entry point for
# the device-archive ingestion pipeline.
#
# Unlike {Minitar::Reader}, which consumes a seekable or sequential stream in
# one traversal, a ResumableReader is fed the same byte batches the read-only
# pipeline delivers: each batch names the archive number, the zero-based
# absolute byte position in the original volume, and the batch bytes.
#
# The reader is a small block-aligned state machine. It never retains a member
# body: body bytes are hashed incrementally for the member credential and handed
# to the caller-provided staging end. Only structural carry bytes, extension
# metadata, and hash progress are kept, so a session can be checkpointed and
# continued by a successor that receives only the bytes still outstanding.
#
# Header resolution follows the archive extensions in this order:
#
# 1. the ordinary POSIX header name (including its prefix);
# 2. the GNU long name (`L` / `././@LongLink`), which replaces it;
# 3. the PAX local `path` (`x`), which wins last.
#
# The effective member size is the ordinary header size unless the member's
# PAX local header supplies `size`. Every extension header's own payload length
# is always read from that extension header's physical size field.
#
# PAX global headers (`g`) contribute only `mtime`; that value becomes the
# default modification time for every later member in the same volume. A PAX
# local `mtime` overrides the effective time for that member alone. The final
# precedence is local PAX `mtime`, then global PAX `mtime`, then the ordinary
# header `mtime`.
class Minitar::ResumableReader
  BLOCK_SIZE = Minitar::PosixHeader::BLOCK_SIZE

  # Raised when a pipeline batch does not continue the contiguous byte stream
  # at the position the reader has already processed.
  class ChunkOffsetError < Minitar::Error; end

  # Raised when a batch addresses a segment that was already consumed and
  # reclaimed by the collection side. A successor can only receive later bytes.
  class ReclaimedSegmentError < ChunkOffsetError; end

  # One pipeline delivery: the archive number, the zero-based absolute offset
  # of +bytes+ in the original volume, and the batch bytes.
  class Chunk
    attr_reader :archive_id, :offset, :bytes

    def initialize(archive_id, offset, bytes)
      unless offset.is_a?(Integer) && offset >= 0
        raise ArgumentError, "chunk offset must be a non-negative integer"
      end

      @archive_id = archive_id
      @offset = offset
      @bytes = bytes.to_s.dup.force_encoding(Encoding::BINARY)
    end

    def self.coerce(archive_id, offset = nil, bytes = nil)
      return archive_id if archive_id.is_a?(Chunk)

      if archive_id.respond_to?(:offset) && archive_id.respond_to?(:bytes) &&
         archive_id.respond_to?(:archive_id)
        return new(archive_id.archive_id, archive_id.offset, archive_id.bytes)
      end

      raise ArgumentError, "chunk bytes are required" if bytes.nil?

      new(archive_id, offset.to_i, bytes)
    end
  end

  # The stable identity handed to the staging factory when a member's formal
  # header has been parsed and its body is about to stream.
  MemberStart = Struct.new(
    :archive_id, :number, :key, :path, :name, :size, :mtime,
    :header_offset, :body_offset, :typeflag,
    keyword_init: true
  )

  # A verified member credential. A credential is only produced after the
  # member's complete header, body, and block padding have been processed and
  # the body SHA-256 has been finalized.
  class Credential
    ATTRIBUTES = %i[
      archive_id number key path name size mtime sha256
      header_offset body_offset typeflag sealed_at
    ].freeze

    attr_reader(*ATTRIBUTES)

    def initialize(attributes = {})
      ATTRIBUTES.each do |attribute|
        value = attributes[attribute]
        value = attributes[attribute.to_s] if value.nil? && attributes.key?(attribute.to_s)
        instance_variable_set(:"@#{attribute}", value)
      end
    end

    # Returns +true+ because credentials are only constructed once verification
    # is complete.
    def sealed? = !@sha256.nil?

    def to_h
      ATTRIBUTES.to_h { |attribute| [attribute, instance_variable_get(:"@#{attribute}")] }
    end

    def inspect
      "#<#{self.class} archive=#{@archive_id.inspect} number=#{@number.inspect} " \
        "path=#{@path.inspect} size=#{@size} sha256=#{@sha256.inspect}>"
    end
  end

  # A handover snapshot. Pass it to {ResumableReader.restore} to continue a
  # member that was unfinished when the previous session stopped. The snapshot
  # carries the incremental SHA-256 state, so the successor never re-reads
  # body bytes from the staging end.
  class Checkpoint
    attr_reader :state

    def initialize(state)
      @state = state
    end

    def [](key) = @state[key]
  end

  # Creates a reader and feeds the whole +data+ volume as a single batch at
  # offset zero. Returns the reader, whose {#credentials} hold every sealed
  # member. The staging block is the same as for {#initialize}.
  def self.ingest(archive_id, data, **options, &staging)
    reader = new(archive_id: archive_id, **options, &staging)
    reader.receive(archive_id, 0, data)
    reader
  end

  # Creates a successor reader from a {Checkpoint} (or its state hash). The
  # staging block is invoked again for the member already in progress so the
  # caller can reattach its persistent staging end by stable credential number.
  def self.restore(checkpoint, staging: nil, **options, &staging_block)
    state = checkpoint.is_a?(Checkpoint) ? checkpoint.state : checkpoint

    reader = new(
      archive_id: state[:archive_id],
      staging: staging || staging_block,
      verify_checksum: state.fetch(:verify_checksum, true),
      verify_padding: state.fetch(:verify_padding, true),
      numberer: options.delete(:numberer),
      **options
    )
    reader.load_checkpoint(state)
    reader
  end

  # Creates a new resumable reader.
  #
  # +archive_id+ is the archive (volume) number supplied by the pipeline. Every
  # batch must name the same archive.
  #
  # The optional +staging+ callable (or block) is called with a {MemberStart}
  # once a member's formal header is resolved and before its first body bytes
  # arrive. It must return an IO-like staging end responding to +#write+; the
  # reader only ever writes body bytes to it and never reads it back. Return
  # +nil+ to hash the body without staging it.
  #
  # +numberer+, if provided, is called with the {MemberStart} and the 1-based
  # member sequence and must return the stable credential number. The default
  # number is `"#{archive_id}-#{sequence:04d}"`; the number assigned to an
  # in-progress member is carried by the checkpoint, so a handover never
  # changes it.
  def initialize(
    archive_id: nil,
    staging: nil,
    verify_checksum: true,
    verify_padding: true,
    numberer: nil,
    &staging_block
  )
    @archive_id = archive_id
    @staging = staging || staging_block
    @verify_checksum = verify_checksum
    @verify_padding = verify_padding
    @numberer = numberer
    reset_state
  end

  # The archive number this reader is accepting batches for.
  attr_reader :archive_id

  # Credentials sealed so far, in sealing order.
  attr_reader :credentials

  # The phase the state machine is currently in: +:header+, +:extension+,
  # +:body+, +:padding+, or +:done+.
  attr_reader :phase

  # The member currently being verified, or +nil+ between members.
  def current_member
    @active
  end

  # Returns the sealed credential for +path+, or +nil+ if that member has not
  # yet been fully verified and sealed.
  def credential_for(path)
    @credentials.find { |credential| credential.path == path }
  end

  # Returns +true+ once the end-of-archive zero block has been reached.
  def finished? = @finished

  # Feeds one pipeline batch. Arguments are either a {Chunk} (or any object with
  # +archive_id+, +offset+, and +bytes+) or the explicit
  # +(archive_id, offset, bytes)+ triple described by the pipeline contract.
  #
  # Batches must continue the contiguous original byte stream: +offset+ must be
  # exactly the position after all bytes already processed or buffered. A batch
  # addressing a consumed segment raises {ReclaimedSegmentError}; a gap raises
  # {ChunkOffsetError}.
  def receive(archive_id_or_chunk, offset = nil, bytes = nil)
    chunk = Chunk.coerce(archive_id_or_chunk, offset, bytes)

    if @archive_id.nil?
      @archive_id = chunk.archive_id
    elsif chunk.archive_id && @archive_id != chunk.archive_id
      raise ChunkOffsetError,
            "archive id mismatch: reader is for #{@archive_id.inspect}, " \
              "batch names #{chunk.archive_id.inspect}"
    end

    expected_offset = @base + @queue.bytesize
    if chunk.offset < expected_offset
      raise ReclaimedSegmentError,
            "batch at offset #{chunk.offset} addresses a segment already " \
              "consumed (stream frontier is #{expected_offset})"
    end
    unless chunk.offset == expected_offset
      raise ChunkOffsetError,
            "batch offset #{chunk.offset} does not continue at #{expected_offset}"
    end

    @queue << chunk.bytes
    process!
    self
  end
  alias feed receive
  alias_method :<<, :receive

  # Captures all state needed for a successor to continue from the current
  # frontier, including extension information, SHA-256 progress, and the small
  # unconsumed carry bytes. Sealed credentials are included for reference.
  def checkpoint
    active =
      if @active
        {
          number: @active.number,
          key: @active.key,
          path: @active.path,
          name: @active.name,
          size: @active.size,
          mtime: @active.mtime,
          typeflag: @active.typeflag,
          header_offset: @active.header_offset,
          body_offset: @active.body_offset,
          body_remaining: @active.body_remaining,
          body_received: @active.body_received,
          pad_remaining: @active.pad_remaining,
          phase: @phase,
          digest: @active.digest.dup
        }
      end

    state = {
      version: 1,
      archive_id: @archive_id,
      base: @base,
      queue: @queue.dup,
      phase: @phase,
      finished: @finished,
      global_mtime: @global_mtime,
      pending_gnu_name: @pending_gnu_name,
      pending_pax_attributes: @pending_pax&.attributes&.dup,
      ext: @ext && {
        kind: @ext[:kind],
        size: @ext[:size],
        content: @ext[:content].dup,
        content_remaining: @ext[:content_remaining],
        pad_remaining: @ext[:pad_remaining],
        header_offset: @ext[:header_offset]
      },
      active: active,
      credentials: @credentials.map(&:to_h),
      member_sequence: @member_sequence,
      numbers: @numbers.to_h,
      verify_checksum: @verify_checksum,
      verify_padding: @verify_padding
    }

    Checkpoint.new(state)
  end

  # Restores reader state from a checkpoint produced by {#checkpoint}. This is
  # used by {.restore}; it is public so a restored reader can also be rebuilt
  # manually.
  def load_checkpoint(state)
    state = state.state if state.is_a?(Checkpoint)

    @archive_id = state[:archive_id]
    @base = state.fetch(:base, 0).to_i
    @queue = state.fetch(:queue, String.new).to_s.dup.force_encoding(Encoding::BINARY)
    @phase = state.fetch(:phase, :header).to_sym
    @finished = !!state[:finished]
    @global_mtime = state[:global_mtime]
    @pending_gnu_name = state[:pending_gnu_name]
    @pending_pax =
      if state[:pending_pax_attributes]
        Minitar::PaxHeader.new(state[:pending_pax_attributes])
      end
    @ext =
      if state[:ext]
        ext = state[:ext]
        {
          kind: ext[:kind].to_sym,
          size: ext[:size].to_i,
          content: ext[:content].to_s.dup.force_encoding(Encoding::BINARY),
          content_remaining: ext[:content_remaining].to_i,
          pad_remaining: ext[:pad_remaining].to_i,
          header_offset: ext[:header_offset].to_i
        }
      end
    @credentials = (state[:credentials] || []).map { |attrs| Credential.new(attrs) }
    @member_sequence = state.fetch(:member_sequence, 0).to_i
    @numbers = Hash[(state[:numbers] || {}).map { |key, number| [key, number] }]
    @verify_checksum = state.fetch(:verify_checksum, true)
    @verify_padding = state.fetch(:verify_padding, true)

    if state[:active]
      active_state = state[:active]
      @active = MemberState.new(
        number: active_state[:number],
        key: active_state[:key],
        path: active_state[:path],
        name: active_state[:name],
        size: active_state[:size],
        mtime: active_state[:mtime],
        typeflag: active_state[:typeflag],
        header_offset: active_state[:header_offset],
        body_offset: active_state[:body_offset],
        digest: active_state[:digest],
        sink: nil,
        body_remaining: active_state[:body_remaining],
        body_received: active_state[:body_received],
        pad_remaining: active_state[:pad_remaining]
      )
      @phase = active_state[:phase] || (@active.body_remaining.positive? ? :body : :padding)
      @active.sink = acquire_sink(@active)
    else
      @active = nil
    end

    self
  end

  private

  MemberState = Struct.new(
    :number, :key, :path, :name, :size, :mtime, :typeflag,
    :header_offset, :body_offset, :digest, :sink,
    :body_remaining, :body_received, :pad_remaining,
    keyword_init: true
  )

  def reset_state
    @base = 0
    @queue = String.new.force_encoding(Encoding::BINARY)
    @phase = :header
    @finished = false
    @global_mtime = nil
    @pending_gnu_name = nil
    @pending_pax = nil
    @ext = nil
    @active = nil
    @credentials = []
    @member_sequence = 0
    @numbers = {}
  end

  def process!
    until @queue.empty? || @finished
      queue_before = @queue.bytesize
      phase_before = @phase

      case @phase
      when :header then process_header_phase
      when :extension then process_extension_phase
      when :body then process_body_phase
      when :padding then process_padding_phase
      else break
      end

      # A phase handler that cannot consume or transition is waiting for more
      # bytes; stop until the next batch arrives instead of spinning.
      progressed = @queue.bytesize != queue_before || @phase != phase_before || @finished
      break unless progressed
    end
  end

  # Removes and returns +length+ bytes from the front of the carry queue and
  # advances the absolute offset base.
  def consume(length)
    return String.new.force_encoding(Encoding::BINARY) if length.zero?

    data = @queue.slice!(0, length)
    @base += data.bytesize
    data
  end

  def process_header_phase
    return if @queue.bytesize < BLOCK_SIZE

    block_offset = @base
    block = consume(BLOCK_SIZE)
    header = Minitar::PosixHeader.from_data(block)

    unless header.valid?
      raise Minitar::InvalidTarStream,
            "invalid tar header magic at byte #{block_offset}"
    end

    if @verify_checksum && !header.empty? && !checksum_valid?(block, header)
      raise Minitar::InvalidTarStream,
            "tar header checksum mismatch at byte #{block_offset}"
    end

    if header.empty?
      @finished = true
      @phase = :done
      return
    end

    if header.pax_global_header?
      start_extension(:global, header, block_offset)
    elsif header.long_name?
      start_extension(:gnu, header, block_offset)
    elsif header.pax_header?
      start_extension(:local, header, block_offset)
    else
      start_member(header, block_offset)
    end
  end

  def checksum_valid?(block, header)
    blanked = block.dup
    blanked[148, 8] = " " * 8
    blanked.bytes.sum == header.checksum
  end

  # The ordinary POSIX name, combining the 155-byte prefix and 100-byte name
  # exactly as Minitar::Reader::EntryStream#full_name does.
  def ordinary_name(header)
    prefix = header.prefix
    if prefix && !prefix.empty?
      File.join(prefix, header.name)
    else
      header.name
    end
  end

  def start_extension(kind, header, block_offset)
    size = header.size
    if size.nil? || size.negative?
      raise Minitar::InvalidTarStream,
            "invalid extension header size at byte #{block_offset}"
    end

    @ext = {
      kind: kind,
      size: size,
      content: String.new.force_encoding(Encoding::BINARY),
      content_remaining: size,
      pad_remaining: (BLOCK_SIZE - (size % BLOCK_SIZE)) % BLOCK_SIZE,
      header_offset: block_offset
    }
    @phase = :extension
  end

  def process_extension_phase
    extension = @ext

    if extension[:content_remaining].positive?
      return if @queue.empty?

      take = [extension[:content_remaining], @queue.bytesize].min
      extension[:content] << consume(take)
      extension[:content_remaining] -= take
      return if extension[:content_remaining].positive?
    end

    if extension[:pad_remaining].positive?
      return if @queue.empty?

      take = [extension[:pad_remaining], @queue.bytesize].min
      consume(take)
      extension[:pad_remaining] -= take
      return if extension[:pad_remaining].positive?
    end

    finish_extension
  end

  def finish_extension
    extension = @ext
    content = extension[:content]

    case extension[:kind]
    when :global
      pax = parse_pax(content, extension[:header_offset])
      if pax.attributes.key?("mtime")
        @global_mtime = Minitar::PosixHeader.normalize_mtime(pax.mtime)
      end
    when :gnu
      @pending_gnu_name = content.rstrip
    when :local
      @pending_pax = parse_pax(content, extension[:header_offset])
    end

    @ext = nil
    @phase = :header
  end

  def parse_pax(content, offset)
    Minitar::PaxHeader.from_data(content)
  rescue ArgumentError => error
    raise Minitar::InvalidTarStream,
          "invalid PAX extension at byte #{offset}: #{error.message}"
  end

  def start_member(header, block_offset)
    @member_sequence += 1
    sequence = @member_sequence

    pax = @pending_pax
    gnu_name = @pending_gnu_name

    path = ordinary_name(header)
    path = gnu_name if gnu_name && !gnu_name.empty?
    path = pax.path if pax && pax.path && !pax.path.empty?

    size = header.size
    size = pax.size if pax && !pax.size.nil?
    if size.nil? || size.negative?
      raise Minitar::InvalidTarStream,
            "invalid member size for #{path.inspect} at byte #{block_offset}"
    end

    mtime = header.mtime
    mtime = @global_mtime if @global_mtime
    if pax && pax.attributes.key?("mtime")
      mtime = Minitar::PosixHeader.normalize_mtime(pax.mtime)
    end

    key = "#{@archive_id}\0#{block_offset}"
    identity =
      MemberStart.new(
        archive_id: @archive_id,
        number: nil,
        key: key,
        path: path,
        name: path,
        size: size,
        mtime: mtime,
        header_offset: block_offset,
        body_offset: block_offset + BLOCK_SIZE,
        typeflag: header.typeflag
      )
    number = assign_number(key, identity, sequence)
    identity.number = number

    member = MemberState.new(
      number: number,
      key: key,
      path: path,
      name: path,
      size: size,
      mtime: mtime,
      typeflag: header.typeflag,
      header_offset: block_offset,
      body_offset: block_offset + BLOCK_SIZE,
      digest: Digest::SHA256.new,
      sink: nil,
      body_remaining: size,
      body_received: 0,
      pad_remaining: (BLOCK_SIZE - (size % BLOCK_SIZE)) % BLOCK_SIZE
    )
    member.sink = @staging ? @staging.call(identity) : nil

    @active = member
    @pending_gnu_name = nil
    @pending_pax = nil
    @phase = :body
  end

  def assign_number(key, identity, sequence)
    return @numbers[key] if @numbers.key?(key)

    number =
      if @numberer
        @numberer.call(identity, sequence)
      else
        "#{@archive_id || "archive"}-#{format("%04d", sequence)}"
      end

    @numbers[key] = number
    number
  end

  def acquire_sink(member)
    return nil unless @staging

    start = MemberStart.new(
      archive_id: @archive_id,
      number: member.number,
      key: member.key,
      path: member.path,
      name: member.name,
      size: member.size,
      mtime: member.mtime,
      header_offset: member.header_offset,
      body_offset: member.body_offset,
      typeflag: member.typeflag
    )
    @staging.call(start)
  end

  def process_body_phase
    member = @active
    return unless member

    if member.body_remaining.positive?
      return if @queue.empty?

      take = [member.body_remaining, @queue.bytesize].min
      body = consume(take)

      member.digest.update(body)
      member.sink&.write(body)

      member.body_received += body.bytesize
      member.body_remaining -= body.bytesize
    end

    return unless member.body_remaining.zero?

    @phase = :padding
  end

  def process_padding_phase
    member = @active
    return unless member

    if member.pad_remaining.positive?
      return if @queue.empty?

      take = [member.pad_remaining, @queue.bytesize].min
      padding = consume(take)

      if @verify_padding && padding.bytes.any? { |byte| byte != 0 }
        raise Minitar::InvalidTarStream,
              "non-zero block padding for #{member.path.inspect}"
      end

      member.pad_remaining -= padding.bytesize
      return if member.pad_remaining.positive?
    end

    seal_member
  end

  def seal_member
    member = @active

    credential = Credential.new(
      archive_id: @archive_id,
      number: member.number,
      key: member.key,
      path: member.path,
      name: member.name,
      size: member.size,
      mtime: member.mtime,
      sha256: member.digest.hexdigest,
      header_offset: member.header_offset,
      body_offset: member.body_offset,
      typeflag: member.typeflag,
      sealed_at: Time.now.utc
    )

    @credentials << credential
    @active = nil
    @phase = :header
    credential
  end
end
