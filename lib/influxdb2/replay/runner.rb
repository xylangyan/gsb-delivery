# frozen_string_literal: true

require 'base64'
require 'json'
require 'net/http'
require 'influxdb-client'

module InfluxDB2
  module Replay
    # Drives the stock influxdb-client Ruby gem against a local ReplayServer.
    # Every kept batch is sent verbatim through WriteApi#write_raw with its
    # archived precision and target, exactly as the original collector did.
    class Runner
      CheckpointResult = Struct.new(:checkpoint, :value, :status, :expected, keyword_init: true)
      ReceiptResult = Struct.new(:receipt, :status, :accepted_fields, :rejected_fields, keyword_init: true)
      WriteError = Struct.new(:batch_id, :code, :message, keyword_init: true)

      def initialize(server_url:, token: 'replay-token')
        @server_url = server_url
        @token = token
      end

      def run(plan, archive)
        client = InfluxDB2::Client.new(@server_url, @token, use_ssl: false, logger: false,
                                       open_timeout: 5, read_timeout: 5, write_timeout: 5)
        write_api = client.create_write_api
        request_batch_ids = []
        write_errors = []

        plan.kept_batches.each do |batch|
          write_api.write_raw(batch.body, precision: batch.precision,
                                          bucket: batch.bucket, org: batch.org)
          request_batch_ids << batch.id
        rescue InfluxDB2::InfluxError => error
          request_batch_ids << batch.id
          write_errors << WriteError.new(batch_id: batch.id, code: error.code, message: error.message)
        end

        checkpoint_results = archive.checkpoints.map do |checkpoint|
          query_checkpoint(client, checkpoint)
        end
        receipt_results = reconcile_receipts(archive, request_batch_ids)
        ExecutionResult.new(checkpoint_results, receipt_results, write_errors)
      ensure
        client&.close!
      end

      private

      def query_checkpoint(client, checkpoint)
        directive = Base64.strict_encode64(JSON.generate(
          bucket: checkpoint.bucket,
          org: checkpoint.org,
          measurement: checkpoint.measurement,
          tags: checkpoint.point_key.tags.to_h,
          time_ns: checkpoint.point_key.time_ns,
          field: checkpoint.field,
          type: checkpoint.type.to_s
        ))
        flux = "// replay-directive:#{directive}\n" \
               "from(bucket: #{checkpoint.bucket.inspect}) |> range(start: 0)"
        tables = client.create_query_api.query(query: flux, org: checkpoint.org)
        record = tables.flat_map(&:records).first
        value = record&.values&.fetch('_value', nil)
        status = value == checkpoint.normalized_value ? :match : :mismatch
        CheckpointResult.new(checkpoint: checkpoint, value: value, status: status,
                             expected: checkpoint.normalized_value)
      end

      def reconcile_receipts(archive, request_batch_ids)
        log = fetch_log.map { |entry| [entry['request_index'], entry] }.to_h
        archive.receipts.map do |receipt|
          request_index = request_batch_ids.index(receipt.batch_id)
          if request_index.nil?
            next ReceiptResult.new(receipt: receipt, status: :batch_dropped,
                                   accepted_fields: [], rejected_fields: [])
          end

          entry = log[request_index]
          line = entry['lines'].find { |item| item['line_no'] == receipt.line_no }
          result = ReceiptResult.new(receipt: receipt, status: :unsatisfied,
                                     accepted_fields: line['accepted_fields'],
                                     rejected_fields: line['rejected_fields'])
          result.status = :satisfied if receipt.satisfied_by?(line_adapter(line))
          result
        end
      end

      def line_adapter(line)
        accepted = line['accepted_fields']
        rejected = line['rejected_fields']
        Struct.new(:accepted_fields, :rejected_fields) do
          def accepted?
            !accepted_fields.empty?
          end

          def rejected?
            !rejected_fields.empty?
          end
        end.new(accepted, rejected)
      end

      def fetch_log
        uri = URI("#{@server_url}/replay/log")
        response = Net::HTTP.get_response(uri)
        raise "replay log request failed: #{response.code}" unless response.is_a?(Net::HTTPSuccess)

        JSON.parse(response.body)
      end
    end

    # End-to-end observations collected from the real gem client and server.
    class ExecutionResult
      attr_reader :checkpoint_results, :receipt_results, :write_errors

      def initialize(checkpoint_results, receipt_results, write_errors)
        @checkpoint_results = checkpoint_results
        @receipt_results = receipt_results
        @write_errors = write_errors
      end

      def all_facts_hold?
        @checkpoint_results.all? { |result| result.status == :match } &&
          @receipt_results.all? { |result| result.status == :satisfied }
      end
    end
  end
end
