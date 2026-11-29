# frozen_string_literal: true

require "set"
require "kafka/archive/support"
require "kafka/archive/manifest"
require "kafka/archive/snapshot"
require "kafka/archive/announcement"

module Kafka
  module Archive
    # Computes the greatest partition prefixes that can safely be handed to an
    # archive program given a writer manifest and a controlled-fetch snapshot.
    #
    # A committed transaction may span partitions. It is only deliverable when
    # every position recorded for it is readable and inside the candidate prefix
    # of its partition. Because a prefix may be shortened when another partition
    # blocks a transaction, the calculation runs to a fixed point: removing a
    # blocked transaction can shorten a prefix, which can in turn block other
    # transactions.
    #
    # Aborted transaction positions and confirmed cleanup holes are skipped.
    # Unknown or unreadable positions never advance a prefix; expected records
    # that cannot be read are marked as needing verification.
    class Reconciler
      Prefix = Struct.new(
        :key, :start_offset, :next_offset, :delivered_offsets, :skipped_offsets,
        :delivered_transaction_ids, :skipped_transaction_ids,
        :blocked_by, :blocking_offset, :blocking_kind, :status, :reason,
        :producer_epoch, :leader_epoch,
        keyword_init: true
      )

      attr_reader :manifest, :snapshot, :previous_announcement, :options

      def self.reconcile(manifest:, snapshot:, previous_announcement: nil, previous: nil, **options)
        new(
          manifest: manifest,
          snapshot: snapshot,
          previous_announcement: previous_announcement,
          previous: previous,
          **options
        ).reconcile
      end

      def self.call(**kwargs)
        reconcile(**kwargs)
      end

      def initialize(manifest:, snapshot:, previous_announcement: nil, previous: nil,
                     partitions: nil, include_unfetched: true, **options)
        @manifest = coerce_manifest(manifest)
        @snapshot = coerce_snapshot(snapshot)
        @previous_announcement = previous_announcement || previous
        @previous_announcement = coerce_announcement(@previous_announcement)
        @partition_filter = normalize_filter(partitions)
        @include_unfetched = include_unfetched != false
        @options = options
      end

      def reconcile
        keys = candidate_partition_keys
        @previous_next = previous_next_offsets
        @starts = keys.each_with_object({}) { |key, starts| starts[key] = start_offset_for(key) }
        @deliverable_transactions = Set.new(committed_transactions.map(&:id))

        prefixes = nil

        loop do
          prefixes = keys.each_with_object({}) do |key, result|
            result[key] = compute_prefix(key)
          end

          undeliverable = committed_transactions.reject do |transaction|
            transaction_deliverable?(transaction, prefixes)
          end

          newly_undeliverable = undeliverable.select do |transaction|
            @deliverable_transactions.include?(transaction.id)
          end

          if newly_undeliverable.empty?
            @prefixes = prefixes
            break
          end

          newly_undeliverable.each { |transaction| @deliverable_transactions.delete(transaction.id) }
        end

        build_announcement(keys)
      end
      alias calculate reconcile
      alias call reconcile

      private

      def coerce_manifest(value)
        value.is_a?(Manifest) ? value : Manifest.load(value)
      end

      def coerce_snapshot(value)
        value.is_a?(Snapshot) ? value : Snapshot.load(value)
      end

      def coerce_announcement(value)
        return nil if value.nil?
        return value if value.is_a?(Announcement)

        Announcement.load(value)
      end

      def normalize_filter(partitions)
        return nil if partitions.nil?

        list =
          case partitions
          when Hash
            partitions.flat_map do |topic, values|
              if values.is_a?(Array)
                values.map { |partition| Support.partition_key(topic, partition) }
              else
                [Support.partition_key(topic, values)]
              end
            end
          when Array
            partitions.map { |entry| Support.parse_partition_key(entry) }
          else
            [Support.parse_partition_key(partitions)]
          end

        Set.new(list)
      end

      def candidate_partition_keys
        keys = Set.new

        snapshot.partition_keys.each { |key| keys << key }
        manifest.partition_keys.each { |key| keys << key }
        previous_announcement.partition_keys.each { |key| keys << key } if previous_announcement

        if @partition_filter
          keys.select! { |key| @partition_filter.include?(key) }
        end

        unless @include_unfetched
          keys.select! { |key| snapshot[key[0], key[1]] }
        end

        keys.to_a.sort_by { |topic, partition| [topic.to_s, partition.to_i] }
      end

      def previous_next_offsets
        return {} if previous_announcement.nil?

        previous_announcement.each_partition.each_with_object({}) do |entry, offsets|
          next if entry.next_offset.nil?

          offsets[entry.key] = entry.next_offset
        end
      end

      def committed_transactions
        @committed_transactions ||= manifest.committed_transactions.select { |transaction| transaction.positions.any? }
      end

      def start_offset_for(key)
        previous = @previous_next[key]
        return previous unless previous.nil?

        snap = snapshot[key[0], key[1]]
        manifest_start = earliest_manifest_offset(key)

        # Never move a prefix backwards because this round's fetch started
        # after the first record. Otherwise an unchanged announcement could
        # suddenly claim a shorter prefix.
        candidates = []
        candidates << snap.first_offset if snap && !snap.first_offset.nil?
        candidates << manifest_start unless manifest_start.nil?

        if candidates.empty?
          0
        else
          candidates.min
        end
      end

      def earliest_manifest_offset(key)
        offsets = []

        manifest.transactions.each do |transaction|
          transaction.positions_for(key[0], key[1]).each do |position|
            offsets.concat(position.offsets)
          end
        end

        manifest.expected_records_for(key[0], key[1]).each do |position|
          offsets.concat(position.offsets)
        end

        offsets.min
      end

      def compute_prefix(key)
        topic, partition = key
        snap = snapshot[topic, partition]
        start = @starts[key]
        position = start

        delivered = []
        skipped = []
        delivered_transactions = Set.new
        skipped_transactions = Set.new
        blocker = nil
        blocking_offset = nil
        blocking_kind = nil
        status = :complete
        reason = :end_of_round

        loop do
          if snap.nil?
            outcome = walk_manifest_only(key, position)
          else
            outcome = walk_snapshot(key, snap, position)
          end

          case outcome[:action]
          when :deliver
            delivered << position
            delivered_transactions << outcome[:transaction_id] if outcome[:transaction_id]
            position += 1
          when :skip
            skipped << position
            skipped_transactions << outcome[:transaction_id] if outcome[:transaction_id]
            position += 1
          when :end
            status = :complete
            reason = outcome[:reason] || :end_of_round
            break
          else
            blocker = outcome[:transaction_id]
            blocking_offset = position
            blocking_kind = outcome[:kind]
            status = outcome[:status]
            reason = outcome[:reason]
            break
          end
        end

        Prefix.new(
          key: key,
          start_offset: start,
          next_offset: position,
          delivered_offsets: delivered,
          skipped_offsets: skipped,
          delivered_transaction_ids: delivered_transactions.to_a.sort,
          skipped_transaction_ids: skipped_transactions.compact.map(&:to_s).uniq.sort,
          blocked_by: blocker,
          blocking_offset: blocking_offset,
          blocking_kind: blocking_kind,
          status: status,
          reason: reason,
          producer_epoch: snap && snap.producer_epoch,
          leader_epoch: snap && snap.leader_epoch
        )
      end

      # Walk one position when there is no snapshot for that partition. Only
      # manifest-proven positions (aborted ranges, cleanup holes, expected
      # records) can be crossed; everything else waits for a future fetch.
      def walk_manifest_only(key, position)
        topic, partition = key
        transaction = transaction_at(topic, partition, position)

        if transaction && transaction.aborted?
          { action: :skip, transaction_id: transaction.id }
        elsif transaction && transaction.pending?
          blocked_outcome(transaction.id, :pending_transaction)
        elsif transaction && transaction.committed?
          # A committed transaction cannot be delivered without its record,
          # even if the manifest itself is complete.
          missing_transaction_outcome(transaction)
        elsif cleanup_hole?(nil, topic, partition, position)
          { action: :skip }
        elsif manifest.expected_record?(topic, partition, position)
          missing_record_outcome(nil, key, position)
        elsif past_known_manifest_extent?(key, position)
          { action: :end, reason: :end_of_round }
        else
          blocked_outcome(nil, :not_fetched, status: :not_fetched, reason: :not_fetched)
        end
      end

      # Walk one position with a controlled-fetch snapshot.
      def walk_snapshot(key, snap, position)
        topic, partition = key

        record = snap.record_at(position)
        transaction = record ? transaction_for_record(record, topic, partition, position) : transaction_at(topic, partition, position)

        if transaction && transaction.pending?
          return blocked_outcome(transaction.id, :pending_transaction)
        end

        if transaction && transaction.committed? && ((record && record.aborted?) || (record && record.control_record?))
          return conflict_outcome(transaction.id, :transaction_status_conflict)
        end

        # Aborted transactions and confirmed cleanup holes are never part of
        # the product. Their positions can be crossed even when they sit at or
        # above the last stable offset, because the manifest confirms them.
        if (transaction && transaction.aborted?) || (record && record.aborted?) || (record && record.control_record?)
          return {
            action: :skip,
            transaction_id: transaction ? transaction.id : (record && record.transaction_id)
          }
        end

        if cleanup_hole?(snap, topic, partition, position)
          if transaction && transaction.committed?
            return conflict_outcome(transaction.id, :cleanup_conflict)
          end

          if record && !record.aborted? && !record.control_record?
            return conflict_outcome(record.transaction_id, :cleanup_conflict)
          end

          return { action: :skip }
        end

        limit = snap.stable_limit

        if !limit.nil? && position >= limit
          # Every other position at or above the last stable offset is not yet
          # part of the product. Let this round end there.
          if transaction && transaction.committed?
            return missing_transaction_outcome(transaction)
          end

          return { action: :end, reason: :end_of_round }
        end

        if record
          if transaction && transaction.committed?
            conflict = transaction_record_conflict(transaction, record, key)
            return conflict_outcome(transaction.id, conflict) if conflict

            unless @deliverable_transactions.include?(transaction.id)
              return missing_transaction_outcome(transaction)
            end

            return { action: :deliver, transaction_id: transaction.id }
          end

          if record.pending?
            return blocked_outcome(record.transaction_id, :pending_transaction)
          end

          return { action: :deliver, transaction_id: record.committed? ? record.transaction_id : nil }
        end

        if transaction && transaction.committed?
          return missing_transaction_outcome(transaction)
        end

        if snap.records.empty? && snap.complete? && limit.nil?
          return { action: :end, reason: :end_of_round }
        end

        if manifest.expected_record?(topic, partition, position)
          return missing_record_outcome(snap, key, position)
        end

        if unresolved_manifest_activity?(key, position)
          return blocked_outcome(nil, :not_fetched, status: :not_fetched, reason: :not_fetched)
        end

        if snap.covered?(position) || snap.complete?
          return blocked_outcome(nil, :gap, status: :needs_verification, reason: :unreadable_gap)
        end

        advancement = retention_or_leader_advanced?(snap, key, position)
        if advancement
          return blocked_outcome(nil, advancement, status: :needs_verification, reason: advancement)
        end

        blocked_outcome(nil, :not_fetched, status: :not_fetched, reason: :not_fetched)
      end

      # True when the manifest mentions a position that this round did not
      # fetch. Such positions wait for a later fetch rather than being treated
      # as readable gaps.
      def unresolved_manifest_activity?(key, position)
        has_transaction = manifest.transactions.any? do |transaction|
          transaction.covers?(key[0], key[1], position)
        end

        has_transaction || manifest.expected_record?(key[0], key[1], position)
      end

      def blocked_outcome(transaction_id, kind, status: :blocked, reason: kind)
        {
          action: :block,
          transaction_id: transaction_id,
          kind: kind,
          status: status,
          reason: reason
        }
      end

      def conflict_outcome(transaction_id, conflict)
        blocked_outcome(
          transaction_id,
          conflict,
          status: :needs_verification,
          reason: conflict
        )
      end

      def missing_transaction_outcome(transaction)
        reason = missing_reason(transaction)
        status = reason == :needs_verification ? :needs_verification : :blocked

        blocked_outcome(
          transaction.id,
          :incomplete_transaction,
          status: status,
          reason: reason || :incomplete_transaction
        )
      end

      def missing_record_outcome(snap, key, position)
        reason = missing_record_reason(snap, key, position)

        case reason
        when :needs_verification, :retention_advanced, :leader_changed, :unreadable_gap
          blocked_outcome(nil, :missing_record, status: :needs_verification, reason: reason)
        when :not_fetched
          blocked_outcome(nil, :not_fetched, status: :not_fetched, reason: :not_fetched)
        else
          blocked_outcome(nil, :missing_record, status: :needs_verification, reason: reason)
        end
      end

      def past_known_manifest_extent?(key, position)
        known = manifest_extent(key)
        !known.nil? && position > known
      end

      def manifest_extent(key)
        offsets = []

        manifest.transactions.each do |transaction|
          transaction.positions_for(key[0], key[1]).each { |position| offsets.concat(position.offsets) }
        end

        manifest.expected_records_for(key[0], key[1]).each { |position| offsets.concat(position.offsets) }
        manifest.cleanup_holes_for(key[0], key[1]).each { |range| offsets.concat(range.to_a) }

        offsets.max
      end

      def transaction_for_record(record, topic, partition, position)
        transaction = transaction_at(topic, partition, position)

        if transaction.nil? && record.transaction_id
          transaction = manifest.transaction(record.transaction_id)
        end

        transaction
      end

      def transaction_at(topic, partition, position)
        key = Support.partition_key(topic, partition)
        candidates = manifest.transactions.select { |transaction| transaction.covers?(key[0], key[1], position) }

        return nil if candidates.empty?

        candidates.find(&:pending?) ||
          candidates.find { |transaction| transaction.committed? && !@deliverable_transactions.include?(transaction.id) } ||
          candidates.find(&:committed?) ||
          candidates.first
      end

      def transaction_record_conflict(transaction, record, key = nil)
        manifest_epoch =
          if key
            manifest.producer_epoch_for(key[0], key[1])
          end

        if manifest_epoch && record.producer_epoch && manifest_epoch != record.producer_epoch
          :producer_epoch_mismatch
        elsif transaction.producer_id && record.producer_id &&
              transaction.producer_id >= 0 && record.producer_id >= 0 &&
              transaction.producer_id != record.producer_id
          :producer_id_mismatch
        elsif transaction.producer_epoch && record.producer_epoch &&
              transaction.producer_epoch != record.producer_epoch
          :producer_epoch_mismatch
        end
      end

      def cleanup_hole?(snap, topic, partition, position)
        (snap && snap.cleanup_hole?(position)) || manifest.cleanup_hole?(topic, partition, position)
      end

      def transaction_deliverable?(transaction, prefixes)
        transaction.positions.all? do |position|
          key = position.key
          previous_next = @previous_next[key]
          partition_prefix = prefixes[key]
          next false if partition_prefix.nil?

          position.ranges.all? do |range|
            # Portions of a transaction that were included in an earlier
            # confirmed announcement are already archived; they need not be
            # fetched again for the transaction to be considered complete.
            next true if previous_next && range.last_offset < previous_next

            range.each_offset.all? do |offset|
              next true if previous_next && offset < previous_next
              next false if offset < partition_prefix.start_offset
              next false if offset >= partition_prefix.next_offset

              snap = snapshot[key[0], key[1]]
              next false if snap.nil?

              record = snap.record_at(offset)
              next true if record.nil? && passed_before?(key, offset)
              next false if record.nil?
              next false if record.aborted? || record.control_record?
              next false if transaction_record_conflict(transaction, record, key)

              true
            end
          end
        end
      end

      # A transaction position at or after a previously announced prefix is
      # already archived. Older rounds therefore remain valid even if their raw
      # fetch data is no longer supplied.
      def passed_before?(key, offset)
        previous_next = @previous_next[key]
        position = previous_announcement && previous_announcement[key[0], key[1]]

        return previous_next <= offset if previous_next

        position && position.next_offset && position.next_offset > offset
      end

      def missing_reason(transaction)
        reasons = transaction.positions.map { |position| position_missing_reason(position) }.compact

        if reasons.include?(:needs_verification) ||
           reasons.any? { |reason| verification_reason?(reason) }
          :needs_verification
        elsif reasons.include?(:not_fetched)
          :not_fetched
        elsif reasons.include?(:aborted)
          :aborted_position
        end
      end

      def position_missing_reason(position)
        key = position.key
        snap = snapshot[key[0], key[1]]
        return nil if position.offsets.all? do |offset|
          @previous_next[key] && offset < @previous_next[key]
        end

        return :not_fetched if snap.nil?

        position.offsets.each do |offset|
          next if @previous_next[key] && offset < @previous_next[key]

          record = snap.record_at(offset)
          next if record && !record.aborted? && !record.control_record?

          return :aborted if record && (record.aborted? || record.control_record?)

          if cleanup_hole?(snap, key[0], key[1], offset)
            return :cleanup_hole
          end

          advancement = retention_or_leader_advanced?(snap, key, offset)
          return :needs_verification if advancement

          # The manifest says this transactional record should be present. If
          # this round explicitly covered the position but the record was not
          # returned, it is not a normal hole: the prefix must be verified.
          return :needs_verification if snap.covered?(offset) || snap.complete?

          return :not_fetched
        end

        nil
      end

      def missing_record_reason(snap, key, position)
        return :not_fetched if snap.nil?

        advancement = retention_or_leader_advanced?(snap, key, position)
        return :needs_verification if advancement

        if snap.first_offset && position < snap.first_offset
          return :needs_verification
        end

        if snap.covered?(position) || snap.complete?
          :unreadable_gap
        else
          :not_fetched
        end
      end

      def retention_or_leader_advanced?(snap, key, position)
        previous_entry = previous_announcement && previous_announcement[key[0], key[1]]

        if previous_entry && previous_entry.leader_epoch && snap.leader_epoch &&
           previous_entry.leader_epoch != snap.leader_epoch
          return :leader_changed
        end

        if previous_entry && snap.first_offset && previous_entry.next_offset &&
           position >= previous_entry.next_offset && position < snap.first_offset
          return :retention_advanced
        end

        if Support.fetch(snap.metadata, :leader_changed, :leadership_changed, default: false)
          return :leader_changed
        end

        if Support.fetch(snap.metadata, :retention_advanced, :log_start_offset_advanced, default: false)
          return :retention_advanced
        end

        nil
      end

      def verification_reason?(reason)
        [
          :retention_advanced,
          :leader_changed,
          :unreadable_gap,
          :producer_epoch_mismatch,
          :producer_id_mismatch,
          :transaction_status_conflict,
          :cleanup_conflict
        ].include?(reason)
      end

      def build_announcement(keys)
        partitions = keys.each_with_object({}) do |key, result|
          prefix = @prefixes[key]
          entry = PartitionAnnouncement.new(
            topic: key[0],
            partition: key[1],
            start_offset: prefix.start_offset,
            next_offset: prefix.next_offset,
            delivered_offsets: prefix.delivered_offsets,
            skipped_offsets: prefix.skipped_offsets,
            delivered_records: delivered_records_for(prefix),
            delivered_transaction_ids: prefix.delivered_transaction_ids,
            skipped_transaction_ids: prefix.skipped_transaction_ids,
            blocked_by: prefix.blocked_by,
            blocking_offset: prefix.blocking_offset,
            blocking_kind: prefix.blocking_kind,
            status: prefix.status,
            reason: prefix.reason,
            producer_epoch: prefix.producer_epoch,
            leader_epoch: prefix.leader_epoch,
            metadata: {
              partition: key[1],
              topic: key[0]
            }
          )

          result[entry.key] = entry
        end

        Announcement.new(
          partitions: partitions,
          generated_at: Time.now,
          confirmed: false,
          previous: previous_announcement,
          metadata: {
            deliverable_transaction_ids: @deliverable_transactions.to_a.sort,
            committed_transaction_ids: committed_transactions.map(&:id).compact.sort
          }
        )
      end

      def delivered_records_for(prefix)
        snap = snapshot[prefix.key[0], prefix.key[1]]
        return [] if snap.nil?

        prefix.delivered_offsets.filter_map do |offset|
          record = snap.record_at(offset)
          record && record.to_h
        end
      end
    end
  end
end
