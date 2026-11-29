# frozen_string_literal: true

require "kafka/archive/support"
require "kafka/archive/record_position"

module Kafka
  module Archive
    # A single transaction as recorded by the write side.
    #
    # A transaction can have records in several topic partitions. Its status is
    # one of `:committed`, `:aborted`, or `:pending`. Only committed
    # transactions may be archived; aborted positions are holes in the product,
    # and pending transactions are blockers.
    class Transaction
      COMMITTED = :committed
      ABORTED = :aborted
      PENDING = :pending

      attr_reader :id, :status, :positions, :producer_id, :producer_epoch, :metadata

      def initialize(id:, status: :pending, positions: [], producer_id: nil, producer_epoch: nil, metadata: {})
        @id = id.nil? ? nil : id.to_s
        @status = Support.normalize_status(status)
        @positions = positions.map { |position| coerce_position(position) }.reject(&:empty?)
        @producer_id = Support.integer(producer_id)
        @producer_epoch = Support.integer(producer_epoch)
        @metadata = metadata || {}
      end

      def self.from_hash(hash, default_topic: nil, default_partition: nil, index: nil)
        id = Support.fetch(hash, :id, :transaction_id, :transactional_id, :txn_id, :name)
        id = "transaction-#{index}" if id.nil? && !index.nil?

        status = transaction_status(hash)
        producer_id = Support.fetch(hash, :producer_id, :pid)
        producer_epoch = Support.fetch(hash, :producer_epoch, :epoch, :producer_generation)

        positions = extract_positions(
          hash,
          default_topic: default_topic,
          default_partition: default_partition,
          producer_id: producer_id,
          producer_epoch: producer_epoch
        )

        new(
          id: id,
          status: status,
          positions: positions,
          producer_id: producer_id,
          producer_epoch: producer_epoch,
          metadata: hash
        )
      end

      def self.transaction_status(hash)
        committed, committed_value = Support.fetch_present(hash, :committed, :is_committed)
        return COMMITTED if committed && Support.truthy?(committed_value)

        aborted, aborted_value = Support.fetch_present(hash, :aborted, :is_aborted)
        return ABORTED if aborted && Support.truthy?(aborted_value)

        status = Support.fetch(hash, :status, :state, :result, :outcome, :transaction_status, :completion)
        Support.normalize_status(status)
      end

      def self.extract_positions(hash, default_topic:, default_partition:, producer_id:, producer_epoch:)
        positions = []

        collection = Support.fetch(hash, :partitions, :topic_partitions, :partition_offsets, :record_locations)
        positions.concat(positions_from_entries(
          Support.extract_partition_entries(
            collection,
            default_topic: Support.fetch(hash, :topic, :topic_name, default: default_topic),
            default_partition: Support.fetch(hash, :partition, :partition_id, default: default_partition)
          ),
          producer_id: producer_id,
          producer_epoch: producer_epoch
        ))

        explicit_present, explicit = Support.fetch_present(hash, :positions, :records, :entries)
        if explicit_present
          positions.concat(positions_from_entries(
            Support.extract_partition_entries(
              explicit,
              default_topic: Support.fetch(hash, :topic, :topic_name, default: default_topic),
              default_partition: Support.fetch(hash, :partition, :partition_id, default: default_partition)
            ),
            producer_id: producer_id,
            producer_epoch: producer_epoch
          ))
        end

        if positions.empty?
          offsets_present, offsets_value = Support.fetch_present(hash, :offsets, :ranges)
          if offsets_present
            positions.concat(positions_from_entries(
              Support.extract_partition_entries(
                offsets_value,
                default_topic: Support.fetch(hash, :topic, :topic_name, default: default_topic),
                default_partition: Support.fetch(hash, :partition, :partition_id, default: default_partition)
              ),
              producer_id: producer_id,
              producer_epoch: producer_epoch
            ))
          end
        end

        if positions.empty?
          topic = Support.fetch(hash, :topic, :topic_name, default: default_topic)
          partition = Support.fetch(hash, :partition, :partition_id, default: default_partition)
          first = Support.fetch(hash, :first_offset, :first, :from, :offset, :first_position)
          last = Support.fetch(hash, :last_offset, :last, :to, :last_position)

          if !topic.nil? && !partition.nil? && !first.nil?
            positions << RecordPosition.new(
              topic: topic,
              partition: partition,
              first_offset: first,
              last_offset: last,
              producer_id: producer_id,
              producer_epoch: producer_epoch
            )
          end
        end

        positions
      end

      def self.positions_from_entries(entries, producer_id:, producer_epoch:)
        entries.filter_map do |location, offsets|
          topic = location[:topic]
          partition = location[:partition]
          next if partition.nil?

          entry_producer_id = producer_id
          entry_producer_epoch = producer_epoch

          if offsets.is_a?(Hash)
            entry_producer_id = Support.fetch(offsets, :producer_id, :pid, default: producer_id)
            entry_producer_epoch = Support.fetch(
              offsets, :producer_epoch, :epoch, :producer_generation,
              default: producer_epoch
            )

            first = Support.fetch(offsets, :first_offset, :first, :from, :start)
            last = Support.fetch(offsets, :last_offset, :last, :to, :end)
            offsets =
              if !first.nil?
                [[first, last || first]]
              else
                Support.fetch(offsets, :offsets, :positions, :records, :ranges)
              end
          end

          # A single-element list of range hashes such as
          # `[{"first_offset" => 1, "last_offset" => 3}]` is a range, not two
          # separate positions.
          if offsets.is_a?(Array) && offsets.length == 1 && offsets.first.is_a?(Hash)
            first = Support.fetch(offsets.first, :first_offset, :first, :from, :start)
            last = Support.fetch(offsets.first, :last_offset, :last, :to, :end)
            if !first.nil?
              offsets = [first, last || first]
            end
          end

          RecordPosition.new(
            topic: topic,
            partition: partition,
            offsets: offsets,
            producer_id: entry_producer_id,
            producer_epoch: entry_producer_epoch
          )
        end
      end

      def self.partition_collection?(value)
        return false unless value.is_a?(Hash)
        return true if Support.fetch_present(value, :topic, :partition, :partition_id, :offsets, :first_offset, :records).first

        value.any? do |key, entry|
          key.to_s.match?(/\A-?\d+\z/) ||
            key.to_s.match?(/\A(?:p|P)\d+\z/) ||
            key.to_s.include?("/") ||
            key.to_s.include?(":") ||
            (entry.is_a?(Hash) && partition_collection?(entry))
        end
      end

      def self.parse_position_collection(collection, default_topic:, producer_id:, producer_epoch:)
        return [] if collection.nil?

        case collection
        when Hash
          if partition_entry?(collection)
            return parse_position_value(
              collection,
              default_topic: Support.fetch(collection, :topic, :topic_name, default: default_topic),
              default_partition: Support.fetch(collection, :partition, :partition_id, :index),
              producer_id: producer_id,
              producer_epoch: producer_epoch
            )
          end

          collection.flat_map do |key, value|
            if value.is_a?(Hash) && partition_entry?(value)
              parse_position_value(
                value,
                default_topic: Support.fetch(value, :topic, :topic_name, default: key_topic(key, default_topic)),
                default_partition: Support.fetch(value, :partition, :partition_id, :index, default: key_partition(key)),
                producer_id: producer_id,
                producer_epoch: producer_epoch
              )
            elsif value.is_a?(Array) || value.is_a?(Integer) || value.is_a?(Range) || value.is_a?(String)
              topic, partition = Support.parse_partition_key(key, default_topic: default_topic)
              parse_position_value(
                value,
                default_topic: topic,
                default_partition: partition,
                producer_id: producer_id,
                producer_epoch: producer_epoch
              )
            elsif value.is_a?(Hash)
              topic, partition = Support.parse_partition_key(key, default_topic: default_topic)
              parse_position_collection(
                value,
                default_topic: topic,
                producer_id: producer_id,
                producer_epoch: producer_epoch
              ).map do |position|
                position
              end
            else
              []
            end
          end
        when Array
          collection.flat_map do |entry|
            if entry.is_a?(Hash)
              topic = Support.fetch(entry, :topic, :topic_name, default: default_topic)
              partition = Support.fetch(entry, :partition, :partition_id, :index)
              parse_position_value(
                entry,
                default_topic: topic,
                default_partition: partition,
                producer_id: producer_id,
                producer_epoch: producer_epoch
              )
            else
              parse_position_value(
                entry,
                default_topic: default_topic,
                default_partition: nil,
                producer_id: producer_id,
                producer_epoch: producer_epoch
              )
            end
          end
        else
          []
        end
      end

      def self.partition_entry?(value)
        return false unless value.is_a?(Hash)

        Support.fetch_present(
          value,
          :topic, :topic_name, :partition, :partition_id, :index,
          :offsets, :positions, :records, :first_offset, :last_offset, :offset, :ranges
        ).first
      end

      def self.parse_position_value(value, default_topic:, default_partition:, producer_id:, producer_epoch:, first_offset: nil, last_offset: nil)
        case value
        when nil
          []
        when RecordPosition
          [value]
        when Hash
          if Support.fetch_present(value, :offset, :offsets, :positions, :first_offset, :last_offset).first
            [RecordPosition.from_hash(
              value,
              default_topic: default_topic,
              default_partition: default_partition
            ).tap do |position|
              position.producer_id ||= producer_id
              position.producer_epoch ||= producer_epoch
            end]
          else
            parse_position_collection(
              value,
              default_topic: default_topic,
              producer_id: producer_id,
              producer_epoch: producer_epoch
            )
          end
        when Array
          if value.length == 2 && value.all? { |entry| Support.integer(entry) }
            [RecordPosition.new(
              topic: default_topic,
              partition: default_partition,
              first_offset: value[0],
              last_offset: value[1],
              producer_id: producer_id,
              producer_epoch: producer_epoch
            )]
          elsif value.all? { |entry| entry.is_a?(Hash) }
            value.map do |entry|
              RecordPosition.from_hash(
                entry,
                default_topic: default_topic,
                default_partition: default_partition
              )
            end
          else
            [RecordPosition.new(
              topic: default_topic,
              partition: default_partition,
              offsets: Support.parse_offsets(value),
              first_offset: first_offset,
              last_offset: last_offset,
              producer_id: producer_id,
              producer_epoch: producer_epoch
            )]
          end
        else
          [RecordPosition.new(
            topic: default_topic,
            partition: default_partition,
            first_offset: value,
            last_offset: last_offset || first_offset,
            producer_id: producer_id,
            producer_epoch: producer_epoch
          )]
        end
      end

      def self.key_topic(key, default_topic)
        topic, _partition = Support.parse_partition_key(key, default_topic: default_topic)
        topic
      end

      def self.key_partition(key)
        _topic, partition = Support.parse_partition_key(key)
        partition
      end

      def committed?
        @status == COMMITTED
      end

      def aborted?
        @status == ABORTED
      end

      def pending?
        @status == PENDING
      end

      def deliverable?
        committed?
      end

      def positions_for(topic, partition)
        key = Support.partition_key(topic, partition)
        @positions.select { |position| position.key == key }
      end

      def offsets_for(topic, partition)
        positions_for(topic, partition).flat_map(&:offsets).uniq.sort
      end

      def covers?(topic, partition, offset)
        positions_for(topic, partition).any? { |position| position.covers?(offset) }
      end

      def partition_keys
        @positions.map(&:key).uniq
      end

      def to_h
        {
          id: @id,
          status: @status,
          producer_id: @producer_id,
          producer_epoch: @producer_epoch,
          positions: @positions.map(&:to_h)
        }
      end

      private

      def coerce_position(value)
        case value
        when RecordPosition
          value
        when Hash
          RecordPosition.from_hash(value)
        else
          RecordPosition.new(topic: nil, partition: nil, first_offset: value)
        end
      end
    end
  end
end
