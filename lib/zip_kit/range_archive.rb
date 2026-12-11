# frozen_string_literal: true

require "zlib"

# Builds standard ZIP archives whose members are reopened from independently-decodable
# raw DEFLATE source blocks along approved half-open byte ranges.
#
# The source blocks arrive as a single-pass feed: each block carries trusted metadata
# (compressed and expanded byte lengths, CRC32 and its original block number) and a body
# source that can only be read once. Approved ranges may overlap, repeat or be out of
# order. A member that takes a whole block preserves the original compressed bytes
# verbatim; any partial slice inflates the block at most once and re-deflates just the
# slice into a spliceable raw DEFLATE segment.
#
# Compressed bytes kept around for in-flight orders are bounded by an explicit per-work
# quota enforced by {BlockManifest}; the only other large working memory is one inflated
# block at a time plus ordinary output buffering.
module ZipKit::RangeArchive
  # Raised for a range that is malformed or reaches past the reopened document.
  InvalidRange = Class.new(ArgumentError)

  # Raised when a single-read block body gets requested a second time.
  BodyAlreadyRead = Class.new(StandardError)

  # Raised when a block body cannot be read as declared.
  BodyReadFailed = Class.new(StandardError)

  # Raised when submitting an order would reserve more compressed bytes than the quota.
  QuotaExceeded = Class.new(StandardError)

  autoload :ByteRange, File.dirname(__FILE__) + "/range_archive/byte_range.rb"
  autoload :SourceBlock, File.dirname(__FILE__) + "/range_archive/source_block.rb"
  autoload :WorkOrder, File.dirname(__FILE__) + "/range_archive/work_order.rb"
  autoload :Segment, File.dirname(__FILE__) + "/range_archive/segment.rb"
  autoload :Planner, File.dirname(__FILE__) + "/range_archive/planner.rb"
  autoload :BlockManifest, File.dirname(__FILE__) + "/range_archive/block_manifest.rb"
  autoload :EntryReport, File.dirname(__FILE__) + "/range_archive/entry_report.rb"
  autoload :Writer, File.dirname(__FILE__) + "/range_archive/writer.rb"
end
