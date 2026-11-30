# frozen_string_literal: true

require 'json'
require_relative 'engine'

module InfluxDB2
  module Replay
    # One archived write request: an indivisible batch that approval can only
    # keep verbatim or delete entirely.
    class Batch
      attr_reader :id, :bucket, :org, :precision, :body, :lines

      def initialize(raw, defaults)
        @id = fetch(raw, 'id')
        @bucket = raw['bucket'] || defaults.fetch('bucket')
        @org = raw['org'] || defaults.fetch('org')
        @precision = raw['precision'] || defaults.fetch('precision')
        @body = fetch(raw, 'body')
        @lines = @body.split("\n", -1).each_with_index.reject { |text, _| text.empty? }.map do |text, index|
          BatchLine.new(batch_id: @id, line_no: index + 1, bucket: @bucket, org: @org,
                        precision: @precision, text: text)
        end
      end

      def bytes
        @body.bytesize
      end

      private

      def fetch(raw, key)
        value = raw[key]
        raise ArgumentError, "batch is missing '#{key}'" if value.nil? || value.to_s.empty?

        value
      end
    end

    # A checkpoint query value that the replay must reproduce exactly.
    class Checkpoint
      attr_reader :bucket, :org, :measurement, :point_key, :field, :type, :value, :label

      def initialize(raw)
        @bucket = fetch(raw, 'bucket')
        @org = fetch(raw, 'org')
        @measurement = fetch(raw, 'measurement')
        tags = raw['tags'] || {}
        time_ns = raw['time_ns']
        time_ns ||= raw['time'].to_i * precision_factor(raw['time_precision'] || 'ns')
        @point_key = PointKey.new(tags, time_ns)
        @field = fetch(raw, 'field')
        @type = fetch(raw, 'type').to_sym
        @value = raw['value']
        @label = raw['label'] || "#{@measurement}#{tags.empty? ? '' : ",#{tags}"} #{@field}@#{time_ns}"
      end

      def matches?(stored)
        return false unless stored
        return false unless stored[:type] == @type

        stored[:value] == normalized_value
      end

      def normalized_value
        case @type
        when :integer, :unsigned then @value.to_i
        when :float then @value.to_f
        when :boolean then @value == true || @value == 'true'
        else @value.to_s
        end
      end

      private

      def precision_factor(precision)
        { 'ns' => 1, 'us' => 1_000, 'ms' => 1_000_000, 's' => 1_000_000_000 }.fetch(precision)
      end

      def fetch(raw, key)
        value = raw[key]
        raise ArgumentError, "checkpoint is missing '#{key}'" if value.nil? || value.to_s.empty?

        value
      end
    end

    # A signed per-line receipt whose accept/reject outcome must be reproduced.
    class ReceiptRequirement
      attr_reader :batch_id, :line_no, :expect, :fields, :label

      def initialize(raw)
        @batch_id = fetch(raw, 'batch_id')
        @line_no = fetch(raw, 'line_no').to_i
        @expect = fetch(raw, 'expect').to_s
        unless %w[rejected accepted].include?(@expect)
          raise ArgumentError, "receipt expect must be 'rejected' or 'accepted', got '#{@expect}'"
        end

        @fields = raw['fields']
        @label = raw['label'] || "#{@batch_id}:#{@line_no} expects #{@expect}"
      end

      def satisfied_by?(result)
        case @expect
        when 'rejected'
          @fields ? @fields.all? { |field| result.rejected_fields.include?(field) } : result.rejected?
        when 'accepted'
          @fields ? @fields.all? { |field| result.accepted_fields.include?(field) } : result.accepted?
        end
      end

      private

      def fetch(raw, key)
        value = raw[key]
        raise ArgumentError, "receipt is missing '#{key}'" if value.nil? || value.to_s.empty?

        value
      end
    end

    # Loads the whole incident case from the archived JSON description.
    class Archive
      attr_reader :batches, :checkpoints, :receipts, :byte_budget, :shard_boundaries

      def initialize(path)
        raw = JSON.parse(File.read(path))
        defaults = raw['defaults'] || {}
        @batches = raw.fetch('batches').map { |item| Batch.new(item, defaults) }
        @checkpoints = (raw['checkpoints'] || []).map { |item| Checkpoint.new(item) }
        @receipts = (raw['receipts'] || []).map { |item| ReceiptRequirement.new(item) }
        @byte_budget = raw['byte_budget']
        @shard_boundaries = raw['shard_boundaries'] || []
        validate_references
      end

      def batch(id)
        @batches.find { |batch| batch.id == id }
      end

      private

      def validate_references
        @receipts.each do |receipt|
          batch = batch(receipt.batch_id)
          raise ArgumentError, "receipt references unknown batch '#{receipt.batch_id}'" unless batch
          if receipt.line_no > batch.lines.length
            raise ArgumentError, "receipt line #{receipt.line_no} exceeds batch '#{batch.id}' " \
                                 "(#{batch.lines.length} lines)"
          end
        end
      end
    end
  end
end
