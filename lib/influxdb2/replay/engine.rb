# frozen_string_literal: true

require_relative 'line_protocol'

module InfluxDB2
  module Replay
    # Point identity within one target and measurement:
    # the complete tag set together with the nanosecond timestamp.
    PointKey = Struct.new(:tags, :time_ns) do
      def initialize(tags, time_ns)
        super(tags.to_a.sort, time_ns)
      end
    end

    # Maps a nanosecond timestamp to the shard id supplied with the case.
    # Boundaries are half-open intervals [start_ns, stop_ns); a point outside
    # every declared interval belongs to the implicit shard named +default+.
    class ShardResolver
      Interval = Struct.new(:start_ns, :stop_ns, :id)

      def initialize(specs)
        @groups = Hash.new { |hash, key| hash[key] = [] }
        Array(specs).each do |spec|
          target = [spec['bucket'], spec['org']]
          intervals = spec['intervals'] || spec['boundaries'] || []
          intervals.each_with_index do |interval, index|
            @groups[target] << Interval.new(
              interval['start_ns'],
              interval['stop_ns'],
              interval['id'] || "shard-#{index}"
            )
          end
          @groups[:default] = @groups[target] if spec['default'] == true
        end
        @groups.each_value { |list| list.sort_by!(&:start_ns) }
      end

      def shard_id(bucket, org, time_ns)
        intervals = @groups[[bucket, org]] || @groups[:default] || []
        match = intervals.find { |interval| time_ns >= interval.start_ns && time_ns < interval.stop_ns }
        match&.id || 'default'
      end
    end

    # One archived line together with the request metadata it was sent with.
    class BatchLine
      attr_reader :batch_id, :line_no, :bucket, :org, :precision, :text, :record, :time_ns

      def initialize(batch_id:, line_no:, bucket:, org:, precision:, text:)
        @batch_id = batch_id
        @line_no = line_no
        @bucket = bucket
        @org = org
        @precision = precision
        @text = text
        @record = LineProtocol.parse(text)
        @time_ns = to_nanoseconds(@record[:timestamp], precision)
      end

      def shard_key(resolver)
        [@bucket, @org, @record[:measurement], resolver.shard_id(@bucket, @org, @time_ns)]
      end

      def point_key
        PointKey.new(@record[:tags], @time_ns)
      end

      PRECISION_FACTOR = {
        'ns' => 1,
        'us' => 1_000,
        'ms' => 1_000_000,
        's' => 1_000_000_000
      }.freeze

      def to_nanoseconds(timestamp, precision)
        factor = PRECISION_FACTOR.fetch(precision) do
          raise ArgumentError, "unsupported precision '#{precision}'"
        end
        timestamp * factor
      end
    end

    # Result of replaying one line through the shard write rules.
    LineResult = Struct.new(:line, :accepted_fields, :rejected_fields, keyword_init: true) do
      def rejected?
        !rejected_fields.empty?
      end

      def accepted?
        !accepted_fields.empty?
      end
    end

    # Simulates the replay endpoint write semantics. Field kinds of every
    # shard are fixed by the first valid write; later writes only overwrite
    # the fields they carry, and a rejected field never cancels fields that
    # were accepted earlier in the same request.
    class Engine
      Shard = Struct.new(:field_types, :points)

      def initialize(resolver: ShardResolver.new([]))
        @resolver = resolver
        @shards = Hash.new { |hash, key| hash[key] = Shard.new({}, {}) }
        @sequence = 0
      end

      # @return [LineResult]
      def apply(line)
        shard = @shards[line.shard_key(@resolver)]
        accepted = []
        rejected = []
        line.record[:fields].each do |field, descriptor|
          existing = shard.field_types[field]
          if existing.nil?
            shard.field_types[field] = descriptor[:type]
            store_field(shard, line, field, descriptor)
            accepted << field
          elsif existing == descriptor[:type]
            store_field(shard, line, field, descriptor)
            accepted << field
          else
            rejected << field
          end
        end
        LineResult.new(line: line, accepted_fields: accepted, rejected_fields: rejected)
      end

      def point_value(bucket, org, measurement, point_key, field)
        shard = @shards[[bucket, org, measurement, @resolver.shard_id(bucket, org, point_key.time_ns)]]
        point = shard.points[point_key]
        return nil unless point

        point[field]
      end

      def field_type(bucket, org, measurement, time_ns, field)
        shard_id = @resolver.shard_id(bucket, org, time_ns)
        @shards[[bucket, org, measurement, shard_id]].field_types[field]
      end

      private

      def store_field(shard, line, field, descriptor)
        point = shard.points[line.point_key] ||= {}
        @sequence += 1
        point[field] = {
          type: descriptor[:type],
          value: descriptor[:value],
          batch_id: line.batch_id,
          line_no: line.line_no,
          sequence: @sequence
        }
      end
    end
  end
end
