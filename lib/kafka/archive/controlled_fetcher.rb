# frozen_string_literal: true

require "kafka/protocol"
require "kafka/archive/snapshot"

module Kafka
  module Archive
    # Performs a controlled fetch for offline reconciliation.
    #
    # This class deliberately bypasses `Kafka::Client#fetch_messages` and the
    # normal consumer path. It keeps control records and aborted batches visible
    # so that the reconciler can verify positions and metadata, and it returns
    # the coverage information needed to distinguish a confirmed hole from a
    # record that should have been readable.
    #
    # The normal consumer API remains unchanged.
    class ControlledFetcher
      Result = Struct.new(:snapshot, :batches, :fetched_partitions, keyword_init: true) do
        def [](topic, partition)
          snapshot[topic, partition]
        end

        def partitions
          snapshot.partitions
        end
      end

      DEFAULT_MAX_BYTES = 10 * 1024 * 1024

      attr_reader :cluster, :logger, :min_bytes, :max_bytes, :max_wait_time, :max_bytes_per_partition

      def initialize(cluster:, logger: nil, min_bytes: 1, max_bytes: DEFAULT_MAX_BYTES,
                     max_wait_time: 1, max_bytes_per_partition: 1_048_576)
        @cluster = cluster
        @logger = TaggedLogger.new(logger)
        @min_bytes = min_bytes
        @max_bytes = max_bytes
        @max_wait_time = max_wait_time
        @max_bytes_per_partition = max_bytes_per_partition
      end

      # Fetches one batch of every requested partition.
      #
      # Accepted forms:
      #
      #   fetch("topic" => { 0 => 42, 1 => :latest })
      #   fetch([{ topic: "topic", partition: 0, offset: 42 }])
      #
      # @return [Result]
      def fetch(positions)
        requests = normalize_positions(positions)
        return empty_result if requests.empty?

        @cluster.add_target_topics(requests.map { |request| request[:topic] }.uniq)
        @cluster.refresh_metadata_if_necessary!

        resolved = requests.map { |request| resolve_request(request) }
        topics_by_broker = group_by_broker(resolved)
        fetched_partitions = {}

        topics_by_broker.each do |broker, topics|
          response = broker.fetch_messages(
            max_wait_time: (@max_wait_time * 1000).to_i,
            min_bytes: @min_bytes,
            max_bytes: @max_bytes,
            topics: topics
          )

          response.topics.each do |fetched_topic|
            fetched_topic.partitions.each do |fetched_partition|
              Protocol.handle_error(fetched_partition.error_code)
              fetched_partitions[Support.partition_key(fetched_topic.name, fetched_partition.partition)] = fetched_partition
            end
          end
        end

        build_result(resolved, fetched_partitions)
      rescue Kafka::ConnectionError, Kafka::LeaderNotAvailable, Kafka::NotLeaderForPartition
        @cluster.mark_as_stale!
        raise
      end
      alias call fetch

      def self.fetch(cluster:, positions:, logger: nil, **options)
        new(cluster: cluster, logger: logger, **options).fetch(positions)
      end

      private

      def empty_result
        Result.new(snapshot: Snapshot.new({}), batches: [], fetched_partitions: {})
      end

      def normalize_positions(positions)
        case positions
        when Hash
          positions.flat_map do |topic, value|
            case value
            when Hash
              value.map do |partition, options|
                offset = options.is_a?(Hash) ? Support.fetch(options, :offset, :position, :fetch_offset, default: :latest) : options
                max_bytes = options.is_a?(Hash) ? Support.fetch(options, :max_bytes) : nil
                { topic: topic, partition: partition, offset: offset, max_bytes: max_bytes }
              end
            when Array
              value.map { |entry| normalize_entry(entry, topic) }
            else
              [normalize_entry(value, topic)]
            end
          end
        when Array
          positions.map do |entry|
            if entry.is_a?(Hash)
              normalize_entry(entry)
            else
              topic, partition, offset = entry
              { topic: topic, partition: partition, offset: offset || :latest, max_bytes: nil }
            end
          end
        else
          []
        end
      end

      def normalize_entry(entry, default_topic = nil)
        if entry.is_a?(Hash)
          {
            topic: Support.fetch(entry, :topic, :topic_name, default: default_topic),
            partition: Support.fetch(entry, :partition, :partition_id, :index),
            offset: Support.fetch(entry, :offset, :position, :fetch_offset, default: :latest),
            max_bytes: Support.fetch(entry, :max_bytes)
          }
        elsif entry.is_a?(Array)
          topic, partition, offset = entry
          {
            topic: topic || default_topic,
            partition: partition,
            offset: offset || :latest,
            max_bytes: nil
          }
        else
          { topic: default_topic, partition: entry, offset: :latest, max_bytes: nil }
        end
      end

      def resolve_request(request)
        offset = request[:offset]

        resolved_offset =
          case offset
          when Integer
            offset
          when :earliest, "earliest"
            @cluster.resolve_offset(request[:topic], request[:partition], :earliest)
          when :latest, "latest", nil
            @cluster.resolve_offset(request[:topic], request[:partition], :latest)
          else
            raise ArgumentError, "invalid fetch offset #{offset.inspect}"
          end

        request.merge(offset: resolved_offset)
      end

      def group_by_broker(requests)
        requests.each_with_object({}) do |request, by_broker|
          broker = @cluster.get_leader(request[:topic], request[:partition])
          by_broker[broker] ||= {}
          by_broker[broker][request[:topic]] ||= {}
          by_broker[broker][request[:topic]][request[:partition]] = {
            fetch_offset: request[:offset],
            max_bytes: request[:max_bytes] || @max_bytes_per_partition
          }
        end
      end

      def build_result(requests, fetched_partitions)
        requested_by_key = requests.each_with_object({}) do |request, hash|
          hash[Support.partition_key(request[:topic], request[:partition])] = request
        end

        partitions = {}

        requested_by_key.each do |key, request|
          fetched_partition = fetched_partitions[key]
          next if fetched_partition.nil?

          snapshot = PartitionSnapshot.from_fetched_partition(
            key[0],
            fetched_partition,
            requested_offset: request[:offset]
          )
          snapshot = with_request_coverage(snapshot, request)
          partitions[key] = snapshot
        end

        Result.new(
          snapshot: Snapshot.new({ partitions: partitions }),
          batches: fetched_partitions.values,
          fetched_partitions: fetched_partitions
        )
      end

      def with_request_coverage(snapshot, request)
        # `from_fetched_partition` discovers coverage from the records it saw.
        # If the broker returned no records at all but the request offset is
        # below the high watermark, the round was truncated (or the log is
        # empty); keeping the empty coverage prevents treating it as a hole.
        return snapshot unless snapshot.records.empty?

        PartitionSnapshot.new(
          topic: snapshot.topic,
          partition: snapshot.partition,
          records: [],
          read_ranges: [],
          cleanup_holes: snapshot.cleanup_holes,
          highwater_mark_offset: snapshot.highwater_mark_offset,
          last_stable_offset: snapshot.last_stable_offset,
          producer_epoch: snapshot.producer_epoch,
          leader_epoch: snapshot.leader_epoch,
          start_offset: request[:offset],
          metadata: snapshot.metadata
        )
      end
    end
  end
end
