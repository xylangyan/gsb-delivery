# frozen_string_literal: true

require "kafka/archive/support"

module Kafka
  module Archive
    # A record observed in a controlled fetch.
    #
    # The controlled fetch intentionally keeps control records and aborted
    # transactions visible to the reconciler. The normal consumer path continues
    # to filter them out.
    class RecordObservation
      attr_reader :offset, :producer_id, :producer_epoch, :transaction_id,
                  :key, :value, :headers, :create_time, :message
      attr_reader :transaction_status

      def initialize(offset:, producer_id: nil, producer_epoch: nil, transaction_id: nil,
                     transaction_status: nil, control_record: false, aborted: nil,
                     transactional: nil, key: nil, value: nil, headers: {},
                     create_time: nil, message: nil)
        @offset = Support.integer(offset)
        raise ArgumentError, "record offset must be an integer" if @offset.nil?

        @producer_id = Support.integer(producer_id)
        @producer_epoch = Support.integer(producer_epoch)
        @transaction_id = transaction_id.nil? ? nil : transaction_id.to_s
        @transaction_status =
          if transaction_status.nil?
            nil
          else
            Support.normalize_status(transaction_status)
          end
        @control_record = control_record == true
        @aborted = aborted.nil? ? nil : Support.truthy?(aborted)
        @transactional =
          if transactional.nil?
            !@producer_id.nil? && @producer_id >= 0
          else
            Support.truthy?(transactional)
          end
        @key = key
        @value = value
        @headers = headers || {}
        @create_time = create_time
        @message = message
      end

      def self.from_hash(hash, default_offset: nil)
        offset = Support.fetch(hash, :offset, :position, default: default_offset)
        control = Support.fetch(hash, :control_record, :is_control_record, :control, :is_control, default: false)
        aborted = Support.fetch(hash, :aborted, :is_aborted, :aborted_transaction)
        status = Support.fetch(hash, :transaction_status, :status, :txn_status)
        transactional = Support.fetch(hash, :in_transaction, :transactional, :is_transactional)

        new(
          offset: offset,
          producer_id: Support.fetch(hash, :producer_id, :pid, :producer),
          producer_epoch: Support.fetch(hash, :producer_epoch, :epoch, :producer_generation),
          transaction_id: Support.fetch(hash, :transaction_id, :transactional_id, :txn_id, :txid),
          transaction_status: status,
          control_record: Support.truthy?(control),
          aborted: aborted,
          transactional: transactional,
          key: Support.fetch(hash, :key),
          value: Support.fetch(hash, :value),
          headers: Support.fetch(hash, :headers, default: {}),
          create_time: Support.fetch(hash, :create_time, :timestamp, :time),
          message: hash
        )
      end

      def self.from_message(message, offset: nil)
        if message.is_a?(Hash)
          return from_hash(message, default_offset: offset)
        end

        new(
          offset: offset || message.offset,
          key: message.key,
          value: message.value,
          headers: message.respond_to?(:headers) ? message.headers : {},
          create_time: message.respond_to?(:create_time) ? message.create_time : nil,
          control_record: message.respond_to?(:is_control_record) && message.is_control_record,
          message: message
        )
      end

      def control_record?
        @control_record
      end

      def aborted?
        @aborted == true ||
          @transaction_status == Transaction::ABORTED
      end

      def committed?
        @transaction_status == Transaction::COMMITTED
      end

      def pending?
        @transaction_status == Transaction::PENDING
      end

      def in_transaction?
        @transactional == true
      end

      def transactional?
        in_transaction?
      end

      def to_h
        {
          offset: @offset,
          producer_id: @producer_id,
          producer_epoch: @producer_epoch,
          transaction_id: @transaction_id,
          transaction_status: @transaction_status,
          control_record: control_record?,
          aborted: aborted?,
          key: @key,
          value: @value,
          headers: @headers,
          create_time: @create_time
        }
      end

      def ==(other)
        other.is_a?(RecordObservation) && other.offset == @offset
      end
    end

    # The controlled-fetch state of one partition.
    class PartitionSnapshot
      attr_reader :topic, :partition, :records, :read_ranges, :cleanup_holes
      attr_reader :highwater_mark_offset, :last_stable_offset
      attr_reader :producer_epoch, :leader_epoch, :leader_id
      attr_reader :metadata, :message_by_offset

      def initialize(topic:, partition:, records: [], read_ranges: nil, cleanup_holes: nil,
                     highwater_mark_offset: nil, last_stable_offset: nil,
                     producer_epoch: nil, leader_epoch: nil, leader_id: nil,
                     start_offset: nil, reliable: true, complete: nil, metadata: {})
        @topic = Support.normalize_topic(topic)
        @partition = Support.normalize_partition(partition)
        @records = normalize_records(records)
        @message_by_offset = @records.transform_values(&:message)
        @metadata = metadata || {}
        @highwater_mark_offset = Support.integer(highwater_mark_offset)
        @last_stable_offset = Support.integer(last_stable_offset)
        @producer_epoch = Support.integer(producer_epoch)
        @leader_epoch = Support.integer(leader_epoch)
        @leader_id = leader_id

        explicit_holes = Support.parse_ranges(cleanup_holes)
        @cleanup_holes = explicit_holes

        @read_ranges = normalize_read_ranges(read_ranges)
        @start_offset = Support.integer(start_offset)
        @reliable = reliable != false
        @complete = complete
      end

      def self.from_hash(hash, topic: nil, partition: nil)
        if hash.is_a?(PartitionSnapshot)
          return hash
        end

        if hash.is_a?(Array)
          return new(topic: topic, partition: partition, records: hash)
        end

        hash = {} unless hash.is_a?(Hash)

        resolved_topic = Support.fetch(hash, :topic, :topic_name, default: topic)
        resolved_partition = Support.fetch(hash, :partition, :partition_id, :index, default: partition)

        records = Support.fetch(hash, :records, :messages, :offsets, :values, :entries)
        records = [] if records.nil?

        read_ranges = Support.fetch(
          hash,
          :read_ranges, :readable_ranges, :fetched_ranges, :coverage_ranges,
          :covered_ranges, :coverage
        )

        holes = Support.fetch(hash, :cleanup_holes, :holes, :compacted_offsets, :cleaned_offsets)

        new(
          topic: resolved_topic,
          partition: resolved_partition,
          records: records,
          read_ranges: read_ranges,
          cleanup_holes: holes,
          highwater_mark_offset: Support.fetch(hash, :highwater_mark_offset, :high_watermark, :hw, :high_watermark_offset),
          last_stable_offset: Support.fetch(hash, :last_stable_offset, :lso, :stable_offset),
          producer_epoch: Support.fetch(hash, :producer_epoch, :producer_generation, :epoch, :generation),
          leader_epoch: Support.fetch(hash, :leader_epoch, :partition_leader_epoch),
          leader_id: Support.fetch(hash, :leader_id, :leader, :node_id),
          start_offset: Support.fetch(hash, :start_offset, :fetch_offset, :first_offset, :from),
          reliable: Support.fetch(hash, :reliable, :trustworthy, :trusted, default: true),
          complete: Support.fetch(hash, :complete, :coverage_complete, :fully_read),
          metadata: hash
        )
      end

      def self.from_fetched_partition(topic, fetched_partition, requested_offset: nil)
        records = []
        aborted_transactions = Array(fetched_partition.aborted_transactions).sort_by(&:first_offset)
        pending_aborts = aborted_transactions.dup
        aborted_producer_ids = {}

        Array(fetched_partition.messages).each do |batch|
          case batch
          when Kafka::Protocol::RecordBatch
            if batch.is_control_batch
              # A control batch ends the transaction for this producer. If it
              # is a commit marker, later batches from the same producer must
              # not inherit the abort. If it is an abort marker, the preceding
              # batches were already marked below.
              if batch.producer_id
                aborted_producer_ids.delete(batch.producer_id)
              end

              batch.records.each do |record|
                records << RecordObservation.new(
                  offset: record.offset,
                  producer_id: batch.producer_id,
                  producer_epoch: batch.producer_epoch,
                  control_record: true,
                  aborted: false,
                  transactional: batch.in_transaction,
                  key: record.key,
                  value: record.value,
                  headers: record.headers,
                  create_time: record.create_time,
                  message: record
                )
              end
              next
            end

            # Kafka reports only the first offset of each aborted transaction.
            # Consume entries as soon as a batch at or after that offset is
            # seen, so stale entries do not paint later transactions from the
            # same producer as aborted.
            while pending_aborts.any? && pending_aborts.first.first_offset <= batch.first_offset
              transaction = pending_aborts.shift
              aborted_producer_ids[transaction.producer_id] = true if batch.in_transaction
            end

            aborted = batch.in_transaction && aborted_producer_ids[batch.producer_id] == true

            batch.records.each do |record|
              records << RecordObservation.new(
                offset: record.offset,
                producer_id: batch.producer_id,
                producer_epoch: batch.producer_epoch,
                control_record: record.is_control_record,
                aborted: aborted,
                transactional: batch.in_transaction,
                key: record.key,
                value: record.value,
                headers: record.headers,
                create_time: record.create_time,
                message: record
              )
            end
          when Kafka::Protocol::MessageSet
            batch.messages.each do |message|
              records << RecordObservation.new(
                offset: message.offset,
                key: message.key,
                value: message.value,
                create_time: message.create_time,
                message: message
              )
            end
          else
            if batch.respond_to?(:offset)
              records << RecordObservation.from_message(batch)
            end
          end
        end

        new(
          topic: topic,
          partition: fetched_partition.partition,
          records: records,
          highwater_mark_offset: fetched_partition.highwater_mark_offset,
          last_stable_offset: fetched_partition.last_stable_offset,
          leader_epoch: fetched_partition.respond_to?(:leader_epoch) ? fetched_partition.leader_epoch : nil,
          start_offset: requested_offset || records.map(&:offset).min,
          metadata: {
            aborted_transactions: aborted_transactions,
            complete: complete_fetch?(fetched_partition, records, requested_offset)
          }
        )
      end

      def self.complete_fetch?(fetched_partition, records, requested_offset = nil)
        limit = fetched_partition.last_stable_offset || fetched_partition.highwater_mark_offset
        return false if limit.nil?

        offsets = records.map(&:offset)
        return true if offsets.empty? && fetched_partition.highwater_mark_offset.to_i == 0 &&
                       (requested_offset.nil? || requested_offset.to_i == 0)

        start = requested_offset.nil? ? offsets.min : requested_offset.to_i
        return false if start.nil?

        # A fetch that reaches the stable limit proves that the partition was
        # fully read from the requested position in this round. Partial or
        # truncated fetches remain explicitly incomplete.
        start <= 0 && !offsets.empty? && offsets.max.to_i + 1 >= limit
      end

      def key
        [@topic, @partition]
      end

      def label
        Support.key_label(@topic, @partition)
      end

      def offsets
        @records.keys.sort
      end

      def first_offset
        @start_offset || offsets.first
      end

      def last_offset
        offsets.last
      end

      def record_at(offset)
        @records[Support.integer(offset)]
      end

      def observed?(offset)
        @records.key?(Support.integer(offset))
      end

      def read_range?(offset)
        value = Support.integer(offset)
        return false if value.nil?

        @read_ranges.any? { |range| range.covers?(value) }
      end

      def cleanup_hole?(offset)
        Support.ranges_cover?(@cleanup_holes, Support.integer(offset))
      end

      def covered?(offset)
        observed?(offset) || read_range?(offset)
      end

      def observed_or_hole?(offset)
        observed?(offset) || cleanup_hole?(offset)
      end

      def max_covered_offset
        candidates = []
        candidates.concat(offsets)
        @read_ranges.each do |range|
          candidates << range.last_offset
        end
        if @complete == true
          limit = stable_limit
          candidates << (limit - 1) unless limit.nil?
        end

        candidates.compact.max
      end

      def stable_limit
        @last_stable_offset ||
          (Support.fetch(@metadata, :highwater_mark_offset, default: @highwater_mark_offset))
      end

      def stable?(offset)
        limit = @last_stable_offset
        return true if limit.nil?

        value = Support.integer(offset)
        !value.nil? && value < limit
      end

      def reliable?
        @reliable
      end

      def complete?
        @complete == true
      end

      def aborted_transactions
        value = Support.fetch(@metadata, :aborted_transactions, :aborted, default: [])
        if value.nil?
          []
        elsif value.is_a?(Hash)
          []
        else
          value
        end
      end

      def to_h
        {
          topic: @topic,
          partition: @partition,
          records: @records.values.sort_by(&:offset).map(&:to_h),
          read_ranges: @read_ranges.map(&:to_h),
          cleanup_holes: @cleanup_holes.map(&:to_h),
          highwater_mark_offset: @highwater_mark_offset,
          last_stable_offset: @last_stable_offset,
          producer_epoch: @producer_epoch,
          leader_epoch: @leader_epoch,
          reliable: @reliable,
          complete: @complete
        }
      end

      private

      def normalize_records(records)
        map = {}

        case records
        when Hash
          records.each do |key, value|
            offset = Support.integer(key)
            if offset.nil?
              next
            end

            observation =
              if value.is_a?(RecordObservation)
                value
              elsif value.is_a?(Hash)
                RecordObservation.from_hash(value, default_offset: offset)
              elsif value.nil?
                RecordObservation.new(offset: offset)
              else
                RecordObservation.from_message(value, offset: offset)
              end
            map[offset] = observation
          end
        when Array
          records.each do |value|
            observation =
              case value
              when RecordObservation
                value
              when Hash
                RecordObservation.from_hash(value)
              when Integer, String
                offset = Support.integer(value)
                offset.nil? ? nil : RecordObservation.new(offset: offset)
              else
                if value.respond_to?(:offset)
                  RecordObservation.from_message(value)
                end
              end
            map[observation.offset] = observation if observation && !observation.offset.nil?
          end
        else
          if records.respond_to?(:messages)
            return normalize_records(records.messages)
          end
        end

        map
      end

      def normalize_read_ranges(read_ranges)
        ranges = Support.parse_ranges(read_ranges)
        return ranges unless ranges.empty?

        sorted = offsets
        return [] if sorted.empty?

        ranges = []
        start = sorted.first
        previous = sorted.first

        sorted.drop(1).each do |offset|
          if offset == previous + 1
            previous = offset
          else
            ranges << Support::OffsetRange.new(first_offset: start, last_offset: previous)
            start = offset
            previous = offset
          end
        end
        ranges << Support::OffsetRange.new(first_offset: start, last_offset: previous)
        ranges
      end
    end

    # The controlled-fetch state for a set of topic partitions.
    class Snapshot
      attr_reader :partitions, :metadata

      def self.load(source)
        new(source)
      end

      def self.parse(source)
        new(source)
      end

      def self.from_file(path)
        new(Support.load_data(path))
      end

      def self.from_fetched_batches(batches, metadata: {})
        partitions = {}

        Array(batches).each do |batch|
          topic = batch.topic
          partition = batch.partition
          records = batch.messages.map { |message| RecordObservation.from_message(message) }

          snap = PartitionSnapshot.new(
            topic: topic,
            partition: partition,
            records: records,
            highwater_mark_offset: batch.highwater_mark_offset,
            last_stable_offset: batch.respond_to?(:last_stable_offset) ? batch.last_stable_offset : nil,
            leader_epoch: batch.leader_epoch,
            start_offset: batch.first_offset,
            metadata: {
              first_offset: batch.first_offset,
              last_offset: batch.last_offset
            }
          )

          partitions[snap.key] = snap
        end

        new({ partitions: partitions, metadata: metadata })
      end

      def self.from_fetched_partitions(fetched_partitions)
        partitions = {}

        fetched_partitions.each do |topic, fetched_partition|
          snap = PartitionSnapshot.from_fetched_partition(topic, fetched_partition)
          partitions[snap.key] = snap
        end

        new({ partitions: partitions })
      end

      def initialize(source = nil, options = nil, **keywords)
        options = Support.merge_options(options, keywords)
        explicit_partitions = Support.fetch(options, :partitions)
        explicit_metadata = Support.fetch(options, :metadata, default: {})

        if source.is_a?(Hash) && (source.key?("partitions") || source.key?(:partitions) ||
                                  source.key?("topics") || source.key?(:topics) ||
                                  source.key?("partition_snapshots") || source.key?(:partition_snapshots))
          data = source
        else
          data = Support.load_data(source)
        end

        # Ruby folds `Snapshot.new("partitions" => ...)` into keywords.
        if data.nil? && !keywords.empty?
          data = { "partitions" => Support.fetch(options, :partitions) }
        end

        @metadata = explicit_metadata || {}

        if data.nil?
          @partitions = normalize_partitions(explicit_partitions || {})
          return
        end

        if data.is_a?(Snapshot)
          @partitions = data.partitions
          @metadata = data.metadata
          return
        end

        if data.is_a?(Array)
          @partitions = normalize_partitions(data)
          return
        end

        unless data.is_a?(Hash)
          raise ArgumentError, "snapshot must be a Hash, an Array of partition snapshots, or a JSON/YAML document"
        end

        embedded = Support.fetch(data, :partitions, :partition_snapshots, :topics)
        if embedded.is_a?(Hash)
          @partitions = normalize_partitions(embedded)
          @metadata = data
        elsif embedded.is_a?(Array)
          @partitions = normalize_partitions(embedded)
          @metadata = data
        elsif partition_hash?(data)
          @partitions = normalize_partitions(data)
          @metadata = data
        else
          @partitions = normalize_partitions(explicit_partitions || {})
          @metadata = data
        end

        if explicit_partitions
          @partitions.merge!(normalize_partitions(explicit_partitions))
        end
      end

      def [](topic, partition)
        @partitions[Support.partition_key(topic, partition)]
      end

      def fetch(topic, partition)
        self[topic, partition]
      end

      def partition_keys
        @partitions.keys
      end

      def each_partition(&block)
        @partitions.each_value(&block)
      end

      def to_h
        {
          partitions: @partitions.each_with_object({}) do |(key, snapshot), hash|
            hash[Support.key_label(key[0], key[1])] = snapshot.to_h
          end
        }
      end

      private

      def normalize_partitions(input)
        result = {}

        case input
        when Hash
          input.each do |key, value|
            if value.is_a?(PartitionSnapshot)
              result[value.key] = value
              next
            end

            topic, partition = Support.partition_key_from_key(key)

            if partition.nil? && value.is_a?(Hash) && Support.nested_partition_map?(value)
              value.each do |nested_key, nested_value|
                nested_topic, nested_partition = Support.partition_key_from_key(nested_key, topic)
                next if nested_partition.nil?

                snapshot = PartitionSnapshot.from_hash(
                  nested_value,
                  topic: nested_topic,
                  partition: nested_partition
                )
                result[snapshot.key] = snapshot
              end
              next
            end

            if value.is_a?(Hash)
              resolved_topic = Support.fetch(value, :topic, :topic_name, default: topic)
              resolved_partition = Support.fetch(value, :partition, :partition_id, :index, default: partition)
              resolved_partition = 0 if resolved_partition.nil?
              snapshot = PartitionSnapshot.from_hash(
                value,
                topic: resolved_topic,
                partition: resolved_partition
              )
            elsif value.respond_to?(:topic) && value.respond_to?(:partition)
              snapshot = snapshot_from_batch(value)
            else
              snapshot = PartitionSnapshot.from_hash(value, topic: topic, partition: partition)
            end

            result[snapshot.key] = snapshot
          end
        when Array
          input.each do |value|
            snapshot =
              if value.is_a?(PartitionSnapshot)
                value
              elsif value.respond_to?(:topic) && value.respond_to?(:partition) && value.respond_to?(:messages)
                snapshot_from_batch(value)
              elsif value.is_a?(Hash)
                PartitionSnapshot.from_hash(value)
              end
            result[snapshot.key] = snapshot if snapshot && snapshot.key[0] && !snapshot.key[1].nil?
          end
        end

        result
      end

      def snapshot_from_batch(batch)
        records = batch.messages.map { |message| RecordObservation.from_message(message) }
        PartitionSnapshot.new(
          topic: batch.topic,
          partition: batch.partition,
          records: records,
          highwater_mark_offset: batch.highwater_mark_offset,
          last_stable_offset: batch.respond_to?(:last_stable_offset) ? batch.last_stable_offset : nil,
          leader_epoch: batch.leader_epoch,
          start_offset: batch.first_offset
        )
      end

      def partition_hash?(data)
        keys = data.keys
        return false if keys.empty?

        known = %w[partitions partition_snapshots topics]
        return false if (keys.map(&:to_s) & known).any?

        data.values.all? do |value|
          value.is_a?(Hash) || value.is_a?(Array) ||
            (value.respond_to?(:topic) && value.respond_to?(:partition))
        end
      end
    end
  end
end
