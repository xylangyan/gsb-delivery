# frozen_string_literal: true

require "kafka/archive/support"

module Kafka
  module Archive
    # A position (or range of positions) in one partition that a writer
    # transaction participated in.
    #
    # The manifest records these positions so that offline reconciliation can
    # prove that every half of a Kafka transaction is present before any of it
    # is handed to the archive.
    class RecordPosition
      attr_reader :topic, :partition, :ranges, :producer_id, :producer_epoch

      def initialize(topic:, partition:, offsets: nil, first_offset: nil, last_offset: nil,
                     producer_id: nil, producer_epoch: nil, producer_generation: nil,
                     record_count: nil, **options)
        @topic = Support.normalize_topic(topic)
        @partition = Support.normalize_partition(partition)
        @producer_id = normalize_integer(producer_id)
        @producer_epoch = normalize_integer(producer_epoch || producer_generation)
        @record_count = record_count.nil? ? nil : Support.integer(record_count)
        @ranges = build_ranges(
          offsets: offsets,
          first_offset: first_offset,
          last_offset: last_offset,
          extra: options
        )
      end

      def self.from_hash(hash, default_topic: nil, default_partition: nil,
                         default_producer_id: nil, default_producer_epoch: nil)
        offsets =
          if hash.key?(:offsets) || hash.key?("offsets")
            Support.fetch(hash, :offsets, :positions, :records)
          elsif hash.key?(:ranges) || hash.key?("ranges")
            Support.fetch(hash, :ranges)
          end

        first = Support.fetch(hash, :first_offset, :first, :from, :start_offset, :start, :offset, :position)
        last = Support.fetch(hash, :last_offset, :last, :to, :end_offset, :end)

        new(
          topic: Support.fetch(hash, :topic, :topic_name, default: default_topic),
          partition: Support.fetch(hash, :partition, :partition_id, :index, default: default_partition),
          offsets: offsets,
          first_offset: first,
          last_offset: last,
          producer_id: Support.fetch(hash, :producer_id, :pid, default: default_producer_id),
          producer_epoch: Support.fetch(hash, :producer_epoch, :epoch, :generation, :producer_generation,
                                       default: default_producer_epoch),
          record_count: Support.fetch(hash, :record_count, :count, :size)
        )
      end

      def offset
        first_offset
      end

      def first_offset
        @ranges.map(&:first_offset).min
      end

      def last_offset
        @ranges.map(&:last_offset).max
      end

      def offsets
        @ranges.flat_map(&:to_a)
      end

      def each_offset(&block)
        return enum_for(:each_offset) unless block_given?

        @ranges.each do |range|
          range.each_offset(&block)
        end
      end

      def covers?(offset)
        @ranges.any? { |range| range.covers?(offset) }
      end

      def empty?
        @ranges.empty?
      end

      def range?
        @ranges.any? { |range| range.first_offset != range.last_offset }
      end

      def record_count
        @record_count || offsets.length
      end

      def to_h
        {
          topic: @topic,
          partition: @partition,
          offsets: @ranges.map do |range|
            range.first_offset == range.last_offset ? range.first_offset : [range.first_offset, range.last_offset]
          end,
          first_offset: first_offset,
          last_offset: last_offset,
          producer_id: @producer_id,
          producer_epoch: @producer_epoch
        }
      end

      def key
        [@topic, @partition]
      end

      private

      def build_ranges(offsets:, first_offset:, last_offset:, extra:)
        ranges = Support.parse_offsets(offsets)
        ranges = Support.parse_offsets(extra.fetch(:ranges, nil)) if ranges.empty? && extra.key?(:ranges)

        if ranges.empty? && !first_offset.nil?
          ranges = [Support::OffsetRange.new(first_offset: first_offset, last_offset: last_offset)]
        end

        ranges
      end

      def normalize_integer(value)
        Support.integer(value)
      end
    end
  end
end
