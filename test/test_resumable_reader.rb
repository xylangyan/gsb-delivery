# frozen_string_literal: true

require "minitest_helper"
require "digest"
require "stringio"

# Acceptance tests for the resumable, chunk-fed Minitar reading entry point.
#
# The specimen volume is the exact 512-byte-block sample described by the
# ingestion pipeline: block 0 carries a PAX global mtime, block 2 a GNU long
# name, block 4 a PAX local path+size header, each extension payload occupies
# the following block, block 6 is the crude formal header with size=1 while the
# local PAX size is 513, the body spans block 7 and the first byte of block 8,
# and block 9 is the next formal member header.
class TestResumableReader < Minitest::Test
  BLOCK = 512
  ARCHIVE_ID = "archive-60122"
  GLOBAL_MTIME = 1_700_000_000
  GNU_LONG_NAME = "device/gnu/#{"g" * 40}-long-name.bin"
  LOCAL_PATH = "device/final/collected-member-0001.bin"
  FIRST_BODY = ("A" * 512 + "B").b
  SECOND_BODY = ("second-member-body-" * 16).b
  EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

  def setup
    @global_pax_content = Minitar::PaxHeader.new("mtime" => GLOBAL_MTIME.to_s).to_s.b
    @local_pax_content =
      Minitar::PaxHeader.new("path" => LOCAL_PATH, "size" => "513").to_s.b
    @sample = build_specimen_volume
    @cut_mid_local_path = cut_inside_local_path_value
    @cut_before_513th_body_byte = 8 * BLOCK
    @cut_block8_first_half_end = 8 * BLOCK + BLOCK / 2
  end

  def test_specimen_volume_matches_required_block_layout
    assert_equal 13 * BLOCK, @sample.bytesize

    assert_equal "g", @sample[0 * BLOCK + 156]
    assert_equal "./PaxHeaders.global", @sample[0 * BLOCK, 100].unpack1("Z100")
    assert_equal "L", @sample[2 * BLOCK + 156]
    assert_equal Minitar::PosixHeader::GNU_EXT_LONG_LINK,
                 @sample[2 * BLOCK, 100].unpack1("Z100")
    assert_equal "x", @sample[4 * BLOCK + 156]
    assert_equal "0", @sample[6 * BLOCK + 156]
    assert_equal 1, @sample[6 * BLOCK + 124, 12].oct

    assert_equal FIRST_BODY[0, 512], @sample[7 * BLOCK, 512]
    assert_equal FIRST_BODY[512], @sample[8 * BLOCK]
    assert_equal "\0".b * 511, @sample[8 * BLOCK + 1, 511]

    assert_equal "0", @sample[9 * BLOCK + 156]
    assert_equal "second-member.txt", @sample[9 * BLOCK, 100].unpack1("Z100")

    path_value_start =
      5 * BLOCK + @local_pax_content.index("path=#{LOCAL_PATH}".b) + "path=".bytesize
    assert path_value_start < @cut_mid_local_path
    assert @cut_mid_local_path < path_value_start + LOCAL_PATH.bytesize
    assert_includes (5 * BLOCK...6 * BLOCK), @cut_mid_local_path
  end

  def test_handover_mid_local_path_recovers_and_finds_next_file_at_block_9
    successor, sinks, checkpoint, first = handover(
      @sample[0, @cut_mid_local_path],
      @cut_mid_local_path
    )

    assert_equal :extension, first.phase
    assert_equal :local, checkpoint.state[:ext][:kind]
    assert checkpoint.state[:ext][:content_remaining].positive?

    assert successor.finished?
    assert_equal 2, successor.credentials.size

    first_credential = successor.credential_for(LOCAL_PATH)
    second_credential = successor.credential_for("second-member.txt")

    assert first_credential, "the first member must adopt the PAX local path"
    assert_equal 6 * BLOCK, first_credential.header_offset
    assert_equal 513, first_credential.size
    assert_equal GLOBAL_MTIME, first_credential.mtime
    assert_equal Digest::SHA256.hexdigest(FIRST_BODY), first_credential.sha256
    assert_equal FIRST_BODY, sinks[first_credential.number].string

    assert second_credential, "the successor must locate the next header at block 9"
    assert_equal 9 * BLOCK, second_credential.header_offset
    assert_equal SECOND_BODY.bytesize, second_credential.size
    assert_equal GLOBAL_MTIME, second_credential.mtime
    assert_equal Digest::SHA256.hexdigest(SECOND_BODY), second_credential.sha256
    assert_equal SECOND_BODY, sinks[second_credential.number].string

    assert_equal ["#{ARCHIVE_ID}-0001", "#{ARCHIVE_ID}-0002"],
                 successor.credentials.map(&:number)
  end

  def test_handover_before_513th_body_byte_continues_hash_and_keeps_number
    sinks = {}
    factory = ->(member) { sinks[member.number] ||= StagingSink.new }

    first = Minitar::ResumableReader.new(archive_id: ARCHIVE_ID, staging: factory)
    first.receive(ARCHIVE_ID, 0, @sample[0, @cut_before_513th_body_byte])

    assert_equal :body, first.phase
    active = first.current_member
    assert_equal 512, active.body_received
    assert_equal 1, active.body_remaining
    credential_number = active.number

    checkpoint = first.checkpoint
    assert_equal 512, checkpoint.state[:active][:body_received]
    assert_kind_of Digest::SHA256, checkpoint.state[:active][:digest]

    successor = Minitar::ResumableReader.restore(checkpoint, staging: factory)
    successor.receive(ARCHIVE_ID, @cut_before_513th_body_byte,
                      @sample[@cut_before_513th_body_byte..])

    first_credential = successor.credential_for(LOCAL_PATH)
    second_credential = successor.credential_for("second-member.txt")

    assert_equal credential_number, first_credential.number
    assert_equal 513, sinks[credential_number].string.bytesize
    assert_equal FIRST_BODY, sinks[credential_number].string
    assert_equal Digest::SHA256.hexdigest(FIRST_BODY), first_credential.sha256
    assert_equal GLOBAL_MTIME, first_credential.mtime

    assert_equal 9 * BLOCK, second_credential.header_offset
    assert_equal Digest::SHA256.hexdigest(SECOND_BODY), second_credential.sha256
    assert_equal GLOBAL_MTIME, second_credential.mtime
  end

  def test_short_receipt_of_block8_second_half_leaves_first_member_unsealed
    sinks = {}
    factory = ->(member) { sinks[member.number] ||= StagingSink.new }

    reader = Minitar::ResumableReader.new(archive_id: ARCHIVE_ID, staging: factory)
    reader.receive(ARCHIVE_ID, 0, @sample[0, @cut_block8_first_half_end])

    assert_equal :padding, reader.phase
    active = reader.current_member
    assert_equal 256, active.pad_remaining
    assert reader.credentials.empty?
    assert_nil reader.credential_for(LOCAL_PATH)

    # The caller's staging end already holds the complete 513 body bytes, but
    # that must not be treated as a signed-off credential.
    assert_equal FIRST_BODY, sinks[active.number].string
    assert_nil reader.credential_for(LOCAL_PATH)

    # Once the missing latter-half padding and the rest of the volume arrive,
    # the unfinished member can still be verified and sealed.
    reader.receive(ARCHIVE_ID, @cut_block8_first_half_end,
                   @sample[@cut_block8_first_half_end..])

    first_credential = reader.credential_for(LOCAL_PATH)
    assert first_credential
    assert_equal Digest::SHA256.hexdigest(FIRST_BODY), first_credential.sha256
    assert_equal 2, reader.credentials.size
    assert_equal Digest::SHA256.hexdigest(SECOND_BODY),
                 reader.credential_for("second-member.txt").sha256
  end

  def test_resume_paused_inside_sha256_compression_block_matches_whole_digest
    body = Random.new(2_026_120_7).bytes(300)
    tar = single_member_tar("long-volume/member.bin", body)
    body_start = BLOCK

    [1, 63, 64, 65, 70, 127, 128, 129, 200, 299, 300].each do |cut_in_body|
      cut = body_start + cut_in_body
      successor, sinks, = resume_chunked(tar, cut, chunk_size: 13)

      credential = successor.credentials.first
      assert credential, "cut at body byte #{cut_in_body} should seal one member"
      assert_equal Digest::SHA256.hexdigest(body), credential.sha256,
                   "digest mismatch resuming at body byte #{cut_in_body} " \
                   "(SHA-256 block offset #{cut_in_body % 64})"
      assert_equal body, sinks[credential.number].string
    end

    # The named pause point lands six bytes into the second 64-byte SHA-256
    # compression block.
    assert_equal 6, 70 % 64
    cut = body_start + 70
    successor, sinks, = resume_chunked(tar, cut, chunk_size: 1)
    credential = successor.credentials.first
    assert_equal Digest::SHA256.hexdigest(body), credential.sha256
    assert_equal body, sinks[credential.number].string
  end

  def test_long_volume_pause_mid_sha_block_resumes_to_whole_digest
    body = Random.new(601_220_711).bytes(5_000)
    tar = single_member_tar("long-volume/big-member.bin", body)

    # 100 body bytes is 36 bytes into the second 64-byte SHA-256 block.
    cut_in_body = 100
    assert_equal 36, cut_in_body % 64
    cut = BLOCK + cut_in_body

    successor, sinks, checkpoint = resume_chunked(tar, cut, chunk_size: 37)
    credential = successor.credentials.first

    assert checkpoint.state[:active], "pause happened mid-member"
    assert_nil successor.current_member
    assert_equal 1, successor.credentials.size
    assert_equal Digest::SHA256.hexdigest(body), credential.sha256
    assert_equal body, sinks[credential.number].string
    assert_equal body.bytesize, credential.size
  end

  def test_credential_number_is_stable_when_same_member_is_reproposed
    successor, _, _, = handover(@sample[0, @cut_mid_local_path], @cut_mid_local_path)
    handover_numbers = successor.credentials.map(&:number)

    fresh = Minitar::ResumableReader.ingest(ARCHIVE_ID, @sample)
    assert_equal handover_numbers, fresh.credentials.map(&:number)

    custom =
      Minitar::ResumableReader.ingest(
        ARCHIVE_ID,
        @sample,
        numberer: ->(member, _sequence) { "CRED-#{member.path}" }
      )
    assert_equal ["CRED-#{LOCAL_PATH}", "CRED-second-member.txt"],
                 custom.credentials.map(&:number)

    reproposed =
      Minitar::ResumableReader.ingest(
        ARCHIVE_ID,
        @sample,
        numberer: ->(member, _sequence) { "CRED-#{member.path}" }
      )
    assert_equal custom.credentials.map(&:number), reproposed.credentials.map(&:number)
  end

  def test_pipeline_offset_contract_enforces_contiguous_original_positions
    reader = Minitar::ResumableReader.new(archive_id: ARCHIVE_ID)
    assert_raises(Minitar::ResumableReader::ChunkOffsetError) do
      reader.receive(ARCHIVE_ID, 10, "x")
    end

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, @sample)
    assert reader.finished?
    assert_raises(Minitar::ResumableReader::ReclaimedSegmentError) do
      reader.receive(ARCHIVE_ID, 0, @sample[0, BLOCK])
    end

    mismatched = Minitar::ResumableReader.new(archive_id: "other-archive")
    assert_raises(Minitar::ResumableReader::ChunkOffsetError) do
      mismatched.receive(ARCHIVE_ID, 0, "\0" * BLOCK)
    end

    chunk = Minitar::ResumableReader::Chunk.new(ARCHIVE_ID, 0, @sample)
    chunk_reader = Minitar::ResumableReader.new
    chunk_reader.receive(chunk)
    assert_equal 2, chunk_reader.credentials.size
  end

  def test_staging_end_is_only_written_and_never_read_back
    sinks = {}
    factory = ->(member) { sinks[member.number] ||= ReadProbingSink.new }

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, @sample, staging: factory)

    first = reader.credential_for(LOCAL_PATH)
    second = reader.credential_for("second-member.txt")
    assert_equal Digest::SHA256.hexdigest(FIRST_BODY), first.sha256
    assert_equal Digest::SHA256.hexdigest(SECOND_BODY), second.sha256
    assert_equal FIRST_BODY, sinks[first.number].string
    assert_equal SECOND_BODY, sinks[second.number].string
    assert_equal 0, sinks[first.number].read_attempts
    assert_equal 0, sinks[second.number].read_attempts
  end

  def test_reader_retains_only_block_carry_after_sealing
    body = ("Z" * 20_000).b
    tar = single_member_tar("big/member.bin", body)

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, tar)
    credential = reader.credentials.first

    assert_equal Digest::SHA256.hexdigest(body), credential.sha256
    assert_nil reader.current_member
    assert reader.instance_variable_get(:@queue).bytesize <= BLOCK

    partial = Minitar::ResumableReader.new(archive_id: ARCHIVE_ID)
    partial.receive(ARCHIVE_ID, 0, tar[0, BLOCK + 100])
    checkpoint = partial.checkpoint
    assert_equal :body, checkpoint.state[:phase]
    assert checkpoint.state[:queue].empty?
    assert_nil checkpoint.state[:active][:content]
  end

  def test_global_pax_uses_only_mtime_and_local_mtime_overrides_per_member
    volume = global_and_local_mtime_volume

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, volume)
    alpha, beta = reader.credentials

    assert_equal "alpha.txt", alpha.path
    assert_equal 1, alpha.size
    assert_equal 1_000, alpha.mtime
    assert_equal Digest::SHA256.hexdigest("A".b), alpha.sha256

    assert_equal "beta.txt", beta.path
    assert_equal 1, beta.size
    assert_equal 2_000.5, beta.mtime
    assert_equal Digest::SHA256.hexdigest("B".b), beta.sha256
  end

  def test_gnu_long_name_replaces_ordinary_name_without_pax
    long_name = "nested/#{"y" * 120}.bin"
    gnu_payload = (long_name + "\0").b
    body = "gnu-body".b
    tar = [
      checked_header("L", Minitar::PosixHeader::GNU_EXT_LONG_LINK, gnu_payload.bytesize),
      gnu_payload.ljust(BLOCK, "\0".b),
      build_tar_file_header("short.txt", "", 0o644, body.bytesize),
      body.ljust(BLOCK, "\0".b),
      "\0".b * BLOCK,
      "\0".b * BLOCK
    ].join

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, tar)
    credential = reader.credentials.first

    assert_equal long_name, credential.path
    assert_equal body.bytesize, credential.size
    assert_equal Digest::SHA256.hexdigest(body), credential.sha256
  end

  def test_ordinary_prefix_and_name_are_combined
    body = "hi".b
    tar =
      build_tar_file_header("name.txt", "prefix/dir", 0o644, body.bytesize) +
      body.ljust(BLOCK, "\0".b) +
      "\0".b * (2 * BLOCK)

    reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, tar)
    assert_equal "prefix/dir/name.txt", reader.credentials.first.path
  end

  def test_checksum_mismatch_is_rejected
    bad = @sample.dup
    bad[0] = "X".b

    assert_raises(Minitar::InvalidTarStream) do
      Minitar::ResumableReader.ingest(ARCHIVE_ID, bad)
    end
  end

  def test_empty_volume_and_directory_member_seal_empty_digest
    empty_reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, "\0".b * (2 * BLOCK))
    assert empty_reader.finished?
    assert empty_reader.credentials.empty?

    directory_tar =
      build_tar_dir_header("directories/", "", 0o755) + "\0".b * (2 * BLOCK)
    directory_reader = Minitar::ResumableReader.ingest(ARCHIVE_ID, directory_tar)
    directory_credential = directory_reader.credentials.first

    assert_equal "directories/", directory_credential.path
    assert_equal 0, directory_credential.size
    assert_equal EMPTY_SHA256, directory_credential.sha256
  end

  def test_ordinary_one_shot_reader_still_handles_specimen
    observed = {}

    Minitar::Reader.open(StringIO.new(@sample)) do |reader|
      reader.each_entry do |entry|
        data = entry.read.b
        observed[entry.full_name] = {
          size: entry.size,
          mtime: entry.mtime,
          sha256: Digest::SHA256.hexdigest(data)
        }
      end
    end

    assert_equal [LOCAL_PATH, "second-member.txt"], observed.keys
    assert_equal 513, observed[LOCAL_PATH][:size]
    assert_equal GLOBAL_MTIME, observed[LOCAL_PATH][:mtime]
    assert_equal Digest::SHA256.hexdigest(FIRST_BODY), observed[LOCAL_PATH][:sha256]
    assert_equal GLOBAL_MTIME, observed["second-member.txt"][:mtime]
    assert_equal Digest::SHA256.hexdigest(SECOND_BODY),
                 observed["second-member.txt"][:sha256]
  end

  private

  # A staging end that behaves like a caller-owned binary sink.
  class StagingSink
    def initialize
      @buffer = String.new.force_encoding(Encoding::BINARY)
    end

    def write(data)
      @buffer << data
      data.bytesize
    end

    def string = @buffer
  end

  # A staging end that proves the reader never borrows bytes back by reading.
  class ReadProbingSink < StagingSink
    attr_reader :read_attempts

    def initialize
      super
      @read_attempts = 0
    end

    def read(*)
      @read_attempts += 1
      raise "Minitar must verify the body hash independently of the staging end"
    end
  end

  def checked_header(type, name, size)
    update_header_checksum(build_header(type, name, "", size, 0o644))
  end

  def build_specimen_volume
    gnu_content = (GNU_LONG_NAME + "\0").b

    [
      checked_header("g", "./PaxHeaders.global", @global_pax_content.bytesize),
      @global_pax_content.ljust(BLOCK, "\0".b),
      checked_header("L", Minitar::PosixHeader::GNU_EXT_LONG_LINK, gnu_content.bytesize),
      gnu_content.ljust(BLOCK, "\0".b),
      build_tar_pax_header("./PaxHeaders.X/first", "", @local_pax_content.bytesize),
      @local_pax_content.ljust(BLOCK, "\0".b),
      build_tar_file_header("crude-first.txt", "", 0o644, 1),
      FIRST_BODY[0, 512],
      FIRST_BODY[512, 1] + "\0".b * 511,
      build_tar_file_header("second-member.txt", "", 0o644, SECOND_BODY.bytesize),
      SECOND_BODY.ljust(BLOCK, "\0".b),
      "\0".b * BLOCK,
      "\0".b * BLOCK
    ].join
  end

  def cut_inside_local_path_value
    marker = "path=#{LOCAL_PATH}".b
    path_value_start =
      5 * BLOCK + @local_pax_content.index(marker) + "path=".bytesize
    path_value_start + (LOCAL_PATH.bytesize / 2)
  end

  def handover(prefix, cut_offset, tail = @sample[cut_offset..])
    sinks = {}
    factory = ->(member) { sinks[member.number] ||= StagingSink.new }

    first = Minitar::ResumableReader.new(archive_id: ARCHIVE_ID, staging: factory)
    first.receive(ARCHIVE_ID, 0, prefix)
    checkpoint = first.checkpoint

    successor = Minitar::ResumableReader.restore(checkpoint, staging: factory)
    successor.receive(ARCHIVE_ID, cut_offset, tail)

    [successor, sinks, checkpoint, first]
  end

  def resume_chunked(tar, cut, chunk_size:)
    sinks = {}
    factory = ->(member) { sinks[member.number] ||= StagingSink.new }

    first = Minitar::ResumableReader.new(archive_id: "long", staging: factory)
    first.receive("long", 0, tar[0, cut])
    checkpoint = first.checkpoint

    successor = Minitar::ResumableReader.restore(checkpoint, staging: factory)

    offset = cut
    tail = tar[cut..]
    position = 0
    while position < tail.bytesize
      piece = tail.byteslice(position, chunk_size)
      successor.receive("long", offset, piece)
      offset += piece.bytesize
      position += piece.bytesize
    end

    [successor, sinks, checkpoint]
  end

  def single_member_tar(path, body)
    [
      build_tar_file_header(path, "", 0o644, body.bytesize),
      body.ljust(BLOCK, "\0".b),
      "\0".b * BLOCK,
      "\0".b * BLOCK
    ].join
  end

  def global_and_local_mtime_volume
    global_content =
      Minitar::PaxHeader.new(
        "mtime" => "1000",
        "path" => "/ignored/global-path",
        "size" => "999999"
      ).to_s.b
    local_beta_content = Minitar::PaxHeader.new("mtime" => "2000.5").to_s.b
    alpha_body = "A".b
    beta_body = "B".b

    [
      checked_header("g", "./PaxHeaders.global", global_content.bytesize),
      global_content.ljust(BLOCK, "\0".b),
      build_tar_file_header("alpha.txt", "", 0o644, alpha_body.bytesize),
      alpha_body.ljust(BLOCK, "\0".b),
      build_tar_pax_header("./PaxHeaders.X/beta", "", local_beta_content.bytesize),
      local_beta_content.ljust(BLOCK, "\0".b),
      build_tar_file_header("beta.txt", "", 0o644, beta_body.bytesize),
      beta_body.ljust(BLOCK, "\0".b),
      "\0".b * BLOCK,
      "\0".b * BLOCK
    ].join
  end
end
