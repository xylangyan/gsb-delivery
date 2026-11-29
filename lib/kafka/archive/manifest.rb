# frozen_string_literal: true

require "kafka/archive/support"
require "kafka/archive/transaction"

module Kafka
  module Archive
    # The write-side manifest used for offline reconciliation.
    #
    # It records, for every transaction, whether it was committed or aborted,
    # and which record positions in which partitions it participated in. It can
    # additionally record the producer generation of each partition, confirmed
    # cleanup holes, and ordinary records that are expected to be readable.
    #
    # The parser accepts hashes, JSON/YAML strings, and file names. Unknown
    # fields are retained in {#metadata}.
    class Manifest
      attr_reader :transactions, :producer_epochs, :cleanup_holes, :expected_records, :partitions, :metadata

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

        # Ruby treats `Manifest.new("transactions" => [...])` as keywords, so
        # fold string-keyed keyword hashes back into the source document.
        if source.nil? && !keywords.empty?
          data = {}
        elsif source.is_a?(Hash) &&
              (source.key?("transactions") || source.key?(:transactions) ||
               source.key?("committed_transactions") || source.key?(:committed_transactions) ||
               source.key?("aborted_transactions") || source.key?(:aborted_transactions) ||
               source.key?("pending_transactions") || source.key?(:pending_transactions))
          data = source
        else
          data = Support.load_data(source)
        end

        data = {} if data.nil?
        data = { "transactions" => data } if data.is_a?(Array)

        unless data.is_a?(Hash)
          raise ArgumentError, "manifest must be a Hash, an Array of transactions, or a JSON/YAML document"
        end

        # A caller may pass the manifest fields as keywords instead of a hash.
        keyword_fields = %i[transactions committed_transactions aborted_transactions
                            pending_transactions producer_epochs cleanup_holes
                            expected_records partitions]
        if data.empty? && keyword_fields.any? { |key| options.key?(key) || options.key?(key.to_s) }
          data = options
        end

        transactions = Support.fetch(options, :transactions)
        producer_epochs = Support.fetch(options, :producer_epochs)
        cleanup_holes = Support.fetch(options, :cleanup_holes)
        expected_records = Support.fetch(options, :expected_records)

        unless data.is_a?(Hash)
          raise ArgumentError, "manifest must be a Hash, an Array of transactions, or a JSON/YAML document"
        end

        @metadata = data
        @transactions = if transactions.nil?
          parse_transactions(data)
        else
          parse_transaction_collection(transactions)
        end
        @partitions = parse_partitions(data)

        @producer_epochs = parse_producer_epochs(data, @partitions)
        @producer_epochs.merge!(normalize_epoch_map(producer_epochs)) unless producer_epochs.nil?

        @cleanup_holes = parse_partition_map(
          first_present(data, :cleanup_holes, :holes, :cleaned_offsets, :compacted_offsets, :garbage_offsets) ||
            cleanup_holes
        )

        @expected_records = parse_expected_records(data, @partitions)
        merge_expected!(@expected_records, expected_records) unless expected_records.nil?

        @transaction_index = build_transaction_index
      end

      def each_transaction(&block)
        @transactions.each(&block)
      end

      def transaction(id)
        return id if id.is_a?(Transaction)
        return nil if id.nil?

        @transaction_index[id.to_s]
      end

      def transactions_for(topic, partition)
        key = Support.partition_key(topic, partition)
        @transactions.select { |transaction| transaction.partition_keys.include?(key) }
      end

      def transaction_at(topic, partition, offset)
        key = Support.partition_key(topic, partition)
        @transactions.find { |transaction| transaction.covers?(key[0], key[1], offset) }
      end

      def transaction_ids_at(topic, partition, offset)
        key = Support.partition_key(topic, partition)
        @transactions.select { |transaction| transaction.covers?(key[0], key[1], offset) }.map(&:id).compact
      end

      def committed_transactions
        @transactions.select(&:committed?)
      end

      def aborted_transactions
        @transactions.select(&:aborted?)
      end

      def pending_transactions
        @transactions.select(&:pending?)
      end

      def producer_epoch_for(topic, partition)
        key = Support.partition_key(topic, partition)
        @producer_epochs[key] || @producer_epochs[legacy_partition_key(key)]
      end

      def producer_generation_for(topic, partition)
        producer_epoch_for(topic, partition)
      end

      def cleanup_holes_for(topic, partition)
        key = Support.partition_key(topic, partition)
        (@cleanup_holes[key] || @cleanup_holes[legacy_partition_key(key)] || [])
      end

      def cleanup_hole?(topic, partition, offset)
        Support.ranges_cover?(cleanup_holes_for(topic, partition), offset)
      end

      def expected_records_for(topic, partition)
        key = Support.partition_key(topic, partition)
        (@expected_records[key] || @expected_records[legacy_partition_key(key)] || [])
      end

      def expected_record?(topic, partition, offset)
        expected_records_for(topic, partition).any? { |position| position.covers?(offset) }
      end

      def expected_offsets_for(topic, partition)
        expected_records_for(topic, partition).flat_map(&:offsets).uniq.sort
      end

      def expected_at?(topic, partition, offset)
        expected_record?(topic, partition, offset) ||
          transaction_ids_at(topic, partition, offset).any? ||
          !transaction_at(topic, partition, offset).nil?
      end

      def partition_keys
        keys = Set.new
        @transactions.each { |transaction| transaction.partition_keys.each { |key| keys << key } }
        @expected_records.each_key { |key| keys << normalize_key(key) unless key.is_a?(String) }
        @cleanup_holes.each_key { |key| keys << normalize_key(key) unless key.is_a?(String) }
        @producer_epochs.each_key { |key| keys << normalize_key(key) unless key.is_a?(String) }
        keys.to_a
      end

      def to_h
        {
          transactions: @transactions.map(&:to_h),
          producer_epochs: @producer_epochs.transform_keys { |key| partition_string(key) },
          cleanup_holes: @cleanup_holes.each_with_object({}) do |(key, ranges), hash|
            hash[partition_string(key)] = ranges.map(&:to_h)
          end,
          expected_records: @expected_records.each_with_object({}) do |(key, positions), hash|
            hash[partition_string(key)] = positions.map(&:to_h)
          end
        }
      end

      def key_for(topic, partition)
        Support.partition_key(topic, partition)
      end

      private

      def parse_transactions(data)
        transactions = []

        explicit = first_present(data, :transactions, :txns, :transaction_list)
        transactions.concat(parse_transaction_collection(explicit)) unless explicit.nil?

        committed = first_present(data, :committed_transactions, :committed)
        transactions.concat(parse_transaction_collection(committed, force_status: Transaction::COMMITTED)) unless committed.nil?

        aborted = first_present(data, :aborted_transactions, :aborted)
        transactions.concat(parse_transaction_collection(aborted, force_status: Transaction::ABORTED)) unless aborted.nil?

        pending = first_present(data, :pending_transactions, :pending, :in_transactions)
        transactions.concat(parse_transaction_collection(pending, force_status: Transaction::PENDING)) unless pending.nil?

        coalesce_transactions(transactions)
      end

      def parse_transaction_collection(collection, force_status: nil)
        case collection
        when nil
          []
        when Hash
          # Either a single transaction object or an id => transaction map.
          if transaction_hash?(collection)
            transaction_from_hash(collection, force_status: force_status)
          else
            collection.each_with_index.flat_map do |(id, value), index|
              if value.is_a?(Hash)
                merged = value.dup
                merged["id"] = id unless Support.fetch_present(merged, :id, :transaction_id, :transactional_id, :txn_id).first
                transaction_from_hash(merged, force_status: force_status, index: index)
              else
                transaction_from_hash({ "id" => id, "status" => value }, force_status: force_status)
              end
            end
          end
        when Array
          collection.each_with_index.flat_map do |entry, index|
            if entry.is_a?(Hash)
              transaction_from_hash(entry, force_status: force_status, index: index)
            else
              [Transaction.new(id: entry, status: force_status || Transaction::PENDING)]
            end
          end
        else
          [Transaction.new(id: collection, status: force_status || Transaction::PENDING)]
        end
      end

      def transaction_from_hash(hash, force_status:, index: nil)
        transaction = Transaction.from_hash(hash, index: index)
        transaction = Transaction.new(
          id: transaction.id,
          status: force_status || transaction.status,
          positions: transaction.positions,
          producer_id: transaction.producer_id,
          producer_epoch: transaction.producer_epoch,
          metadata: transaction.metadata
        ) if force_status
        [transaction]
      end

      def transaction_hash?(hash)
        Support.fetch_present(
          hash,
          :id, :transaction_id, :transactional_id, :txn_id,
          :positions, :partitions, :records, :status, :committed, :aborted,
          :state, :result
        ).first
      end

      def coalesce_transactions(transactions)
        grouped = {}

        transactions.each do |transaction|
          key = transaction.id || "transaction-#{grouped.length}"
          if grouped[key]
            existing = grouped[key]
            statuses = [existing.status, transaction.status]
            status =
              if statuses.include?(Transaction::PENDING)
                Transaction::PENDING
              elsif statuses.include?(Transaction::ABORTED)
                Transaction::ABORTED
              else
                Transaction::COMMITTED
              end

            grouped[key] = Transaction.new(
              id: key,
              status: status,
              positions: existing.positions + transaction.positions,
              producer_id: existing.producer_id || transaction.producer_id,
              producer_epoch: existing.producer_epoch || transaction.producer_epoch,
              metadata: existing.metadata
            )
          else
            grouped[key] = transaction
          end
        end

        grouped.values
      end

      def parse_partitions(data)
        collection = first_present(data, :partitions, :partition_state, :partition_metadata, :producer_state)

        case collection
        when nil
          {}
        when Array
          collection.each_with_object({}) do |entry, hash|
            next unless entry.is_a?(Hash)

            topic = first_present(entry, :topic, :topic_name)
            partition = first_present(entry, :partition, :partition_id, :index)
            next if topic.nil? || partition.nil?

            hash[Support.partition_key(topic, partition)] = entry
          end
        when Hash
          collection.each_with_object({}) do |(key, entry), hash|
            next unless entry.is_a?(Hash)

            topic = first_present(entry, :topic, :topic_name)
            partition = first_present(entry, :partition, :partition_id, :index)

            if topic.nil? || partition.nil?
              topic, partition = Support.parse_partition_key(key)
            end
            next if topic.nil? || partition.nil?

            hash[Support.partition_key(topic, partition)] = entry
          end
        else
          {}
        end
      end

      def parse_producer_epochs(data, partitions)
        epochs = {}

        collection = first_present(
          data,
          :producer_epochs, :producer_generations, :producer_epoch, :generations,
          :partition_epochs, :partition_generations
        )
        epochs.merge!(normalize_epoch_map(collection)) unless collection.nil?

        partitions.each do |key, entry|
          epoch = first_present(entry, :producer_epoch, :producer_generation, :epoch, :generation)
          epochs[key] = Support.integer(epoch) unless epoch.nil?
        end

        epochs
      end

      def normalize_epoch_map(collection)
        return {} if collection.nil?

        case collection
        when Hash
          epochs = {}
          Support.extract_partition_entries(collection).each do |location, value|
            epoch = value.is_a?(Hash) ? first_present(value, :producer_epoch, :producer_generation, :epoch, :generation) : value
            next if location[:partition].nil? || epoch.nil?

            epochs[Support.partition_key(location[:topic], location[:partition])] = Support.integer(epoch)
          end
          epochs
        when Array
          collection.each_with_object({}) do |entry, epochs|
            next unless entry.is_a?(Hash)

            topic = first_present(entry, :topic, :topic_name)
            partition = first_present(entry, :partition, :partition_id)
            epoch = first_present(entry, :producer_epoch, :producer_generation, :epoch, :generation)
            next if topic.nil? || partition.nil? || epoch.nil?

            epochs[Support.partition_key(topic, partition)] = Support.integer(epoch)
          end
        else
          {}
        end
      end

      def parse_expected_records(data, partitions)
        records = {}

        collection = first_present(
          data,
          :expected_records, :records, :record_positions, :expected_positions,
          :partition_records, :ordinary_records
        )
        merge_expected!(records, collection) unless collection.nil?

        partitions.each do |key, entry|
          value = first_present(entry, :expected_records, :records, :record_positions)
          next if value.nil?

          merge_expected!(records, { key => value })
        end

        records
      end

      def merge_expected!(records, collection)
        case collection
        when Hash
          if position_hash?(collection) && !Support.partition_entry_hash?(collection)
            position = RecordPosition.from_hash(collection)
            records[position.key] ||= []
            records[position.key] << position if position.key[0] && position.key[1]
          else
            Support.extract_partition_entries(collection).each do |location, offsets|
              topic = location[:topic]
              partition = location[:partition]
              next if partition.nil?

              position = RecordPosition.new(
                topic: topic,
                partition: partition,
                offsets: offsets
              )
              records[position.key] ||= []
              records[position.key] << position unless position.empty?
            end
          end
        when Array
          collection.each do |entry|
            if entry.is_a?(Hash) && !Support.partition_entry_hash?(entry)
              merge_expected!(records, entry)
            elsif entry.is_a?(Hash)
              position = RecordPosition.from_hash(entry)
              if position.key[0] && position.key[1]
                records[position.key] ||= []
                records[position.key] << position
              end
            else
              Support.extract_partition_entries(entry).each do |location, offsets|
                position = RecordPosition.new(
                  topic: location[:topic],
                  partition: location[:partition],
                  offsets: offsets
                )
                next if position.empty? || position.key[1].nil?

                records[position.key] ||= []
                records[position.key] << position
              end
            end
          end
        end
      end

      def parse_partition_map(collection)
        result = {}

        case collection
        when Hash
          collection.each do |key, value|
            if value.is_a?(Hash) && nested_partition_map?(key, value)
              value.each do |nested_key, nested_value|
                topic, partition = Support.parse_partition_key(nested_key, default_topic: key.to_s)
                next if partition.nil?

                result[Support.partition_key(topic, partition)] = Support.parse_ranges(nested_value)
              end
              next
            end

            if value.is_a?(Hash) && first_present(value, :topic, :topic_name, :partition, :partition_id)
              topic = first_present(value, :topic, :topic_name)
              partition = first_present(value, :partition, :partition_id)
              ranges = first_present(value, :offsets, :ranges, :holes)
            else
              topic, partition = Support.parse_partition_key(key)
              ranges = value
            end
            next if topic.nil? || partition.nil?

            result[Support.partition_key(topic, partition)] = Support.parse_ranges(ranges)
          end
        when Array
          collection.each do |entry|
            next unless entry.is_a?(Hash)

            topic = first_present(entry, :topic, :topic_name)
            partition = first_present(entry, :partition, :partition_id)
            ranges = first_present(entry, :offsets, :ranges, :holes)
            next if topic.nil? || partition.nil?

            result[Support.partition_key(topic, partition)] = Support.parse_ranges(ranges)
          end
        end

        result
      end

      def nested_partition_map?(key, value)
        return false unless value.is_a?(Hash)
        return false if first_present(value, :topic, :topic_name, :partition, :partition_id)
        return false if first_present(value, :offsets, :ranges, :holes, :first_offset, :last_offset)

        value.keys.any? do |nested_key|
          nested_key.is_a?(Integer) || nested_key.to_s.match?(/\A(?:p|P)?\d+\z/)
        end
      end

      def position_hash?(hash)
        Support.fetch_present(hash, :offsets, :positions, :first_offset, :offset, :ranges).first
      end

      def build_transaction_index
        @transactions.each_with_object({}) do |transaction, index|
          next if transaction.id.nil?

          index[transaction.id] = transaction
        end
      end

      def first_present(hash, *keys)
        present, value = Support.fetch_present(hash, *keys)
        present ? value : nil
      end

      def normalize_key(key)
        Support.parse_partition_key(key)
      end

      def legacy_partition_key(key)
        key
      end

      def partition_string(key)
        key.is_a?(Array) ? "#{key[0]}/#{key[1]}" : key.to_s
      end
    end
  end
end
