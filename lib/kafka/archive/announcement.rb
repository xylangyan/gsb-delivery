# frozen_string_literal: true

require "json"
require "time"
require "kafka/archive/support"

module Kafka
  module Archive
    # One partition's published position after a reconciliation round.
    class PartitionAnnouncement
      attr_reader :topic, :partition, :next_offset, :start_offset
      attr_reader :delivered_offsets, :skipped_offsets, :delivered_records
      attr_reader :delivered_transaction_ids, :skipped_transaction_ids
      attr_reader :blocked_by, :blocking_offset, :blocking_kind, :status, :reason
      attr_reader :producer_epoch, :leader_epoch, :metadata

      def initialize(topic:, partition:, next_offset:, start_offset: nil,
                     delivered_offsets: [], skipped_offsets: [], delivered_records: [],
                     delivered_transaction_ids: [], skipped_transaction_ids: [],
                     blocked_by: nil, blocking_offset: nil, blocking_kind: nil,
                     status: :complete, reason: nil, producer_epoch: nil,
                     leader_epoch: nil, metadata: {})
        @topic = Support.normalize_topic(topic)
        @partition = Support.normalize_partition(partition)
        @start_offset = Support.integer(start_offset)
        @next_offset = Support.integer(next_offset)
        @delivered_offsets = Array(delivered_offsets).map { |offset| Support.integer(offset) }.compact.sort
        @skipped_offsets = Array(skipped_offsets).map { |offset| Support.integer(offset) }.compact.sort
        @delivered_records = Array(delivered_records)
        @delivered_transaction_ids = Array(delivered_transaction_ids).compact.map(&:to_s)
        @skipped_transaction_ids = Array(skipped_transaction_ids).compact.map(&:to_s)
        @blocked_by = blocked_by.nil? ? nil : blocked_by.to_s
        @blocking_offset = Support.integer(blocking_offset)
        @blocking_kind = blocking_kind.nil? ? nil : blocking_kind.to_sym
        @status = status.to_sym
        @reason = reason.nil? ? nil : reason.to_sym
        @producer_epoch = Support.integer(producer_epoch)
        @leader_epoch = Support.integer(leader_epoch)
        @metadata = metadata || {}
      end

      def self.from_hash(hash, topic: nil, partition: nil)
        hash = {} unless hash.is_a?(Hash)

        blocked_by = Support.fetch(hash, :blocked_by, :blocking_transaction, :transaction_id, :blocked_transaction)
        reason = Support.fetch(hash, :reason, :blocking_reason, :message)
        status_present, explicit_status = Support.fetch_present(hash, :status, :state)
        status =
          if status_present && !explicit_status.nil?
            explicit_status
          elsif blocked_by
            :blocked
          elsif %w[needs_verification uncertain unreadable missing].include?(reason.to_s)
            :needs_verification
          else
            :complete
          end

        new(
          topic: Support.fetch(hash, :topic, :topic_name, default: topic),
          partition: Support.fetch(hash, :partition, :partition_id, :index, default: partition),
          next_offset: Support.fetch(hash, :next_offset, :next_position, :next, :delivered_next, :position),
          start_offset: Support.fetch(hash, :start_offset, :from),
          delivered_offsets: Support.fetch(hash, :delivered_offsets, :delivered, default: []),
          skipped_offsets: Support.fetch(hash, :skipped_offsets, :skipped, default: []),
          delivered_records: Support.fetch(hash, :delivered_records, :records, default: []),
          delivered_transaction_ids: Support.fetch(hash, :delivered_transaction_ids, :delivered_transactions, default: []),
          skipped_transaction_ids: Support.fetch(hash, :skipped_transaction_ids, :skipped_transactions, default: []),
          blocked_by: blocked_by,
          blocking_offset: Support.fetch(hash, :blocking_offset, :blocked_at, :blocked_offset),
          blocking_kind: Support.fetch(hash, :blocking_kind, :blocker_kind, :blocked_kind),
          status: status,
          reason: reason,
          producer_epoch: Support.fetch(hash, :producer_epoch, :producer_generation),
          leader_epoch: Support.fetch(hash, :leader_epoch),
          metadata: hash
        )
      end

      def key
        [@topic, @partition]
      end

      def label
        Support.key_label(@topic, @partition)
      end

      def delivered_range
        return nil if @delivered_offsets.empty?

        [@delivered_offsets.first, @delivered_offsets.last]
      end

      def delivered_prefix_range
        return nil if @start_offset.nil? || @next_offset.nil? || @next_offset <= @start_offset

        [@start_offset, @next_offset - 1]
      end

      def blocked?
        @status == :blocked
      end

      def needs_verification?
        @status == :needs_verification || @status == :uncertain
      end

      def unavailable?
        @status == :unavailable || @status == :not_fetched
      end

      def complete?
        @status == :complete
      end

      def okay?
        blocked? == false && needs_verification? == false && unavailable? == false
      end

      def to_h
        {
          topic: @topic,
          partition: @partition,
          next_offset: @next_offset,
          start_offset: @start_offset,
          delivered_offsets: @delivered_offsets,
          skipped_offsets: @skipped_offsets,
          delivered_range: delivered_range,
          delivered_prefix_range: delivered_prefix_range,
          delivered_transaction_ids: @delivered_transaction_ids,
          skipped_transaction_ids: @skipped_transaction_ids,
          blocked_by: @blocked_by,
          blocking_offset: @blocking_offset,
          blocking_kind: @blocking_kind,
          status: @status,
          reason: @reason,
          producer_epoch: @producer_epoch,
          leader_epoch: @leader_epoch,
          delivered_records: @delivered_records
        }
      end
    end

    # A reloadable announcement of the partition prefixes that are safe to
    # deliver to the archive. It is intentionally plain data so that it can be
    # persisted as JSON and used as the starting point of the next round.
    class Announcement
      attr_reader :partitions, :generated_at, :metadata, :previous
      attr_accessor :confirmed

      def self.load(source)
        new(source)
      end

      def self.parse(source)
        new(source)
      end

      def self.from_file(path)
        new(Support.load_data(path))
      end

      def initialize(source = nil, options = nil, **keywords)
        options = Support.merge_options(options, keywords)
        confirmed = Support.fetch(options, :confirmed, default: true)
        previous = Support.fetch(options, :previous)
        explicit_metadata = Support.fetch(options, :metadata, default: {})
        explicit_partitions = Support.fetch(options, :partitions)

        if source.is_a?(Hash) && (source.key?("partitions") || source.key?(:partitions) ||
                                  source.key?("partition_announcements") || source.key?(:partition_announcements))
          data = source
        else
          data = Support.load_data(source)
        end

        # Ruby folds `Announcement.new("partitions" => ...)` into keywords.
        if data.nil? && !keywords.empty?
          data = { "partitions" => explicit_partitions }
        end

        @confirmed = confirmed != false
        @previous = previous
        @metadata = explicit_metadata || {}

        if data.nil?
          @partitions = normalize_partitions(explicit_partitions || {})
          @generated_at = Support.fetch(options, :generated_at, default: Time.now)
          return
        end

        if data.is_a?(Announcement)
          @partitions = data.partitions
          @generated_at = data.generated_at
          @confirmed = data.confirmed?
          @metadata = data.metadata
          @previous = data.previous
          return
        end

        unless data.is_a?(Hash)
          raise ArgumentError, "announcement must be a Hash, an Announcement, or a JSON/YAML document"
        end

        @metadata = data
        @generated_at = parse_time(Support.fetch(data, :generated_at, :created_at, :timestamp,
                                                  default: Support.fetch(options, :generated_at))) || Time.now
        @confirmed = Support.fetch(data, :confirmed, :acknowledged, default: @confirmed) != false

        embedded = Support.fetch(data, :partitions, :partition_announcements, :topics)
        @partitions = normalize_embedded(embedded, explicit_partitions)
        if explicit_partitions
          @partitions.merge!(normalize_partitions(explicit_partitions))
        end
      end

      def [](topic, partition = nil)
        if partition.nil? && topic.is_a?(Array)
          topic, partition = topic
        end

        @partitions[Support.partition_key(topic, partition)]
      end

      def partition(topic, partition)
        self[topic, partition]
      end

      def next_offset_for(topic, partition)
        entry = self[topic, partition]
        entry && entry.next_offset
      end

      def blocked_by_for(topic, partition)
        entry = self[topic, partition]
        entry && entry.blocked_by
      end
      alias blocking_transaction_for blocked_by_for

      def blocking_offset_for(topic, partition)
        entry = self[topic, partition]
        entry && entry.blocking_offset
      end

      def status_for(topic, partition)
        entry = self[topic, partition]
        entry && entry.status
      end

      def each_partition(&block)
        @partitions.each_value(&block)
      end

      def partition_keys
        @partitions.keys
      end

      def confirmed?
        @confirmed != false
      end

      def confirm!
        @confirmed = true
        self
      end

      def blocked?(topic = nil, partition = nil)
        if topic.nil?
          @partitions.values.any?(&:blocked?)
        else
          entry = self[topic, partition]
          entry ? entry.blocked? : false
        end
      end

      def needs_verification?(topic = nil, partition = nil)
        if topic.nil?
          @partitions.values.any?(&:needs_verification?)
        else
          entry = self[topic, partition]
          entry ? entry.needs_verification? : false
        end
      end

      def next_offsets
        @partitions.each_with_object({}) do |(key, entry), result|
          result[key] = entry.next_offset
        end
      end

      def blockers
        @partitions.each_with_object({}) do |(key, entry), result|
          result[key] = entry.blocked_by if entry.blocked_by
        end
      end

      def skipped_offsets
        @partitions.each_with_object({}) do |(key, entry), result|
          result[key] = entry.skipped_offsets
        end
      end

      def delivered_offsets
        @partitions.each_with_object({}) do |(key, entry), result|
          result[key] = entry.delivered_offsets
        end
      end

      def to_h
        {
          generated_at: @generated_at.utc.iso8601(6),
          confirmed: confirmed?,
          partitions: @partitions.each_with_object({}) do |(key, entry), result|
            result[Support.key_label(key[0], key[1])] = entry.to_h
          end
        }
      end

      def to_json(*args)
        JSON.generate(to_h, *args)
      end

      def save(path)
        File.write(path, JSON.pretty_generate(to_h))
        path
      end
      alias write save

      private

      def normalize_embedded(embedded, explicit_partitions)
        return normalize_partitions(explicit_partitions || {}) if embedded.nil?

        normalize_partitions(embedded)
      end

      def normalize_partitions(input)
        result = {}

        case input
        when Hash
          input.each do |key, value|
            if value.is_a?(PartitionAnnouncement)
              result[value.key] = value
              next
            end

            topic, partition = Support.parse_partition_key(key)
            value = {} unless value.is_a?(Hash)
            resolved_topic = Support.fetch(value, :topic, :topic_name, default: topic)
            resolved_partition = Support.fetch(value, :partition, :partition_id, :index, default: partition)
            entry = PartitionAnnouncement.from_hash(
              value,
              topic: resolved_topic,
              partition: resolved_partition
            )
            result[entry.key] = entry
          end
        when Array
          input.each do |value|
            entry =
              if value.is_a?(PartitionAnnouncement)
                value
              elsif value.is_a?(Hash)
                PartitionAnnouncement.from_hash(value)
              end
            result[entry.key] = entry if entry && entry.key[0] && !entry.key[1].nil?
          end
        end

        result
      end

      def parse_time(value)
        return value if value.is_a?(Time)
        return nil if value.nil?

        Time.parse(value.to_s)
      rescue ArgumentError
        nil
      end
    end
  end
end
