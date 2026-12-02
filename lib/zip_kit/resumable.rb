# frozen_string_literal: true

# Resumable, crash-safe ZIP export built on top of the stateless
# {ZipKit::ZipWriter}.
#
# The workflow models partner originals being appended into one downloadable
# archive object by short-lived export jobs:
#
# * {ZipKit::Resumable::MemoryObjectStorage} and
#   {ZipKit::Resumable::SparseOffsetStorage} implement the conditional-append
#   storage contract (`append(expected_end:)` plus `query_request`).
# * {ZipKit::Resumable::JobLedger} is the durable job account with run fencing.
# * {ZipKit::Resumable::EvidenceGate} decides whether bytes left by a dead job
#   are a complete, verifiable entry or orphan bytes to skip.
# * {ZipKit::Resumable::ResumableExporter} drives writing, recovery and the
#   central-directory finalization across job restarts.
# * {ZipKit::Resumable::ArchiveInspector} reads the resulting central directory
#   (including ZIP64 offsets) back from a storage double.
#
# The original `ZipKit::Streamer#open { ... }` direct write-and-close API is
# untouched and remains the right tool for one-shot archives.

require_relative "../zip_kit"

require_relative "resumable/errors"
require_relative "resumable/storage"
require_relative "resumable/sparse_object_storage"
require_relative "resumable/source"
require_relative "resumable/ledger"
require_relative "resumable/entry_evidence"
require_relative "resumable/inspector"
require_relative "resumable/recipient"
require_relative "resumable/exporter"

module ZipKit
  # Namespace for the resumable export / recovery layer.
  module Resumable; end
end
