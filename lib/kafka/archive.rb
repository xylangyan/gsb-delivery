# frozen_string_literal: true

require "kafka/archive/support"
require "kafka/archive/record_position"
require "kafka/archive/transaction"
require "kafka/archive/manifest"
require "kafka/archive/snapshot"
require "kafka/archive/announcement"
require "kafka/archive/reconciler"
require "kafka/archive/controlled_fetcher"

module Kafka
  # Offline, transaction-aware reconciliation of partition prefixes with an
  # archive program.
  #
  # The classes in this module are deliberately independent from the normal
  # consumer path. They never alter `Kafka::Fetcher`, `Kafka::Consumer`, or the
  # records yielded by `Kafka::Client#fetch_messages`.
  module Archive
    class << self
      def load_manifest(source)
        Manifest.load(source)
      end

      def load_snapshot(source)
        Snapshot.load(source)
      end

      def load_announcement(source)
        Announcement.load(source)
      end

      def reconcile(manifest:, snapshot:, previous_announcement: nil, previous: nil, **options)
        snapshot = snapshot.snapshot if snapshot.is_a?(ControlledFetcher::Result)

        Reconciler.new(
          manifest: manifest,
          snapshot: snapshot,
          previous_announcement: previous_announcement || previous,
          **options
        ).reconcile
      end

      def deliverable_prefixes(**options)
        reconcile(**options)
      end
    end
  end

  # Convenience aliases for callers that prefer a flatter namespace.
  ArchiveManifest = Archive::Manifest unless const_defined?(:ArchiveManifest, false)
  WriterManifest = Archive::Manifest unless const_defined?(:WriterManifest, false)
  TransactionManifest = Archive::Manifest unless const_defined?(:TransactionManifest, false)
  ArchiveReconciler = Archive::Reconciler unless const_defined?(:ArchiveReconciler, false)
  ArchiveAnnouncement = Archive::Announcement unless const_defined?(:ArchiveAnnouncement, false)
  DeliveryAnnouncement = Archive::Announcement unless const_defined?(:DeliveryAnnouncement, false)
  ArchiveSnapshot = Archive::Snapshot unless const_defined?(:ArchiveSnapshot, false)
  ControlledFetch = Archive::ControlledFetcher unless const_defined?(:ControlledFetch, false)
  ArchiveControlledFetcher = Archive::ControlledFetcher unless const_defined?(:ArchiveControlledFetcher, false)
end

module Kafka
  module Archive
    WriterManifest = Manifest unless const_defined?(:WriterManifest, false)
    TransferManifest = Manifest unless const_defined?(:TransferManifest, false)
    DeliveryAnnouncement = Announcement unless const_defined?(:DeliveryAnnouncement, false)
    ArchiveAnnouncement = Announcement unless const_defined?(:ArchiveAnnouncement, false)
    Checkpoint = Announcement unless const_defined?(:Checkpoint, false)
    ControlledFetch = ControlledFetcher unless const_defined?(:ControlledFetch, false)
  end
end
