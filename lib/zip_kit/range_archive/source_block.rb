# frozen_string_literal: true

# Describes one independently-decodable raw DEFLATE block. The metadata (compressed byte
# length, expanded byte length, CRC32 and the original block number) is trusted and supplied
# out of band; the compressed bytes themselves are pulled lazily from a body source that is
# only ever read once.
#
# Every block is self-contained: its raw DEFLATE stream needs no dictionary from a previous
# block and stays a valid spliceable unit when the blocks get reordered or repeated.
class ZipKit::RangeArchive::SourceBlock
  # @return [Integer] the original block number within the source document
  attr_reader :block_number

  # @return [Integer] trusted compressed byte length of the raw DEFLATE body
  attr_reader :compressed_size

  # @return [Integer] trusted expanded (plaintext) byte length
  attr_reader :uncompressed_size

  # @return [Integer] trusted CRC32 of the expanded bytes
  attr_reader :crc32

  # @param block_number [Integer] original block number, must be non-negative
  # @param compressed_size [Integer] trusted compressed byte length, must be non-negative
  # @param uncompressed_size [Integer] trusted expanded byte length, must be non-negative
  # @param crc32 [Integer] trusted CRC32 of the expanded bytes
  # @param body [#read] a single-read source of the compressed bytes; it must yield
  #   exactly `compressed_size` bytes when read once
  def initialize(block_number:, compressed_size:, uncompressed_size:, crc32:, body:)
    unless block_number.is_a?(Integer) && block_number >= 0
      raise ArgumentError, "block_number must be non-negative"
    end
    unless compressed_size.is_a?(Integer) && compressed_size >= 0
      raise ArgumentError, "compressed_size must be non-negative"
    end
    unless uncompressed_size.is_a?(Integer) && uncompressed_size >= 0
      raise ArgumentError, "uncompressed_size must be non-negative"
    end
    raise ArgumentError, "crc32 must be an Integer" unless crc32.is_a?(Integer)
    raise ArgumentError, "the body source must respond to #read" unless body.respond_to?(:read)

    @block_number = block_number
    @compressed_size = compressed_size
    @uncompressed_size = uncompressed_size
    @crc32 = crc32
    @body = body
    @consumed = false
  end

  # @return [Boolean] whether the compressed body has already been pulled
  def consumed?
    @consumed
  end

  # Pulls the compressed bytes exactly once. A second call raises, since the body source
  # is single-read. The returned string is owned by the caller; the block keeps no copy
  # beyond what the caller chooses to retain elsewhere.
  #
  # @return [String] the raw DEFLATE bytes, binary encoded
  def read_compressed_body!
    raise ZipKit::RangeArchive::BodyAlreadyRead, "block #{@block_number} has already been read once" if @consumed

    bytes = @body.read(@compressed_size)
    if bytes.nil?
      raise ZipKit::RangeArchive::BodyReadFailed, "the body source for block #{@block_number} returned no data"
    end
    bytes = bytes.b
    if bytes.bytesize != @compressed_size
      raise ZipKit::RangeArchive::BodyReadFailed,
        "block #{@block_number} declared #{@compressed_size} compressed bytes but the source returned #{bytes.bytesize}"
    end
    @consumed = true
    bytes
  end
end
