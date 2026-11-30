# frozen_string_literal: true

require 'json'
require 'base64'
require 'time'
require 'uri'
require_relative 'engine'

module InfluxDB2
  module Replay
    # Transport-free implementation of the duty-machine write endpoint.
    # It turns one parsed HTTP request into a [status, headers, body] response
    # using the replay write rules, so it can be driven directly in tests or
    # mounted behind any HTTP transport (see ReplayServer).
    #
    # Write rules:
    #   POST /api/v2/write - line protocol writes; the first write fixes each
    #     shard's field kinds, later type conflicts reject only that field, and
    #     an earlier accepted line in the same request is never rolled back.
    #   POST /api/v2/query - Flux queries carrying a replay directive comment
    #   GET  /replay/log   - every per-line accept/reject decision as JSON
    class ReplayEndpoint
      FLUX_TYPES = {
        integer: 'long',
        unsigned: 'unsignedLong',
        float: 'double',
        boolean: 'boolean',
        string: 'string'
      }.freeze

      def initialize(resolver: ShardResolver.new([]))
        @resolver = resolver
        @engine = Engine.new(resolver: resolver)
        @mutex = Mutex.new
        @requests = []
      end

      attr_reader :requests

      # @return [Array(Integer, Hash, String)]
      def call(method:, uri:, body:, headers: {})
        target = uri.to_s
        path, query = target.split('?', 2)
        params = URI.decode_www_form(query || '').to_h
        if method == 'POST' && path == '/api/v2/write'
          handle_write(params, body.to_s)
        elsif method == 'POST' && path == '/api/v2/query'
          handle_query(body.to_s)
        elsif method == 'GET' && path == '/replay/log'
          [200, { 'Content-Type' => 'application/json' }, JSON.generate(@requests)]
        elsif method == 'GET' && (path == '/health' || path == '/ping')
          [204, {}, '']
        else
          [404, { 'Content-Type' => 'text/plain' }, "unknown route #{method} #{path}"]
        end
      rescue StandardError => error
        [500, { 'Content-Type' => 'text/plain' }, "internal error: #{error.message}"]
      end

      def handle_write(params, body)
        precision = params.fetch('precision', 'ns')
        bucket = params.fetch('bucket')
        org = params.fetch('org')
        entry = { request_index: @requests.length, bucket: bucket, org: org,
                  precision: precision, bytes: body.bytesize, lines: [] }

        body.split("\n", -1).each_with_index do |text, index|
          next if text.empty?

          line = BatchLine.new(batch_id: "request-#{entry[:request_index]}", line_no: index + 1,
                               bucket: bucket, org: org, precision: precision, text: text)
          result = @mutex.synchronize { @engine.apply(line) }
          entry[:lines] << {
            line_no: index + 1,
            accepted_fields: result.accepted_fields,
            rejected_fields: result.rejected_fields
          }
        end

        @mutex.synchronize { @requests << entry }
        dropped = entry[:lines].sum { |line| line[:rejected_fields].length }
        return [204, {}, ''] if dropped.zero?

        message = "partial write: field type conflict detected; dropped=#{dropped}"
        [400,
         { 'Content-Type' => 'application/json', 'X-Platform-Error-Code' => 'invalid' },
         JSON.generate(code: 'invalid', message: message)]
      end

      def handle_query(body)
        token = body[/replay-directive:([A-Za-z0-9+\/=]+)/, 1]
        directive = JSON.parse(Base64.decode64(token))
        stored = @mutex.synchronize do
          @engine.point_value(directive['bucket'], directive['org'], directive['measurement'],
                              PointKey.new(directive['tags'] || {}, directive['time_ns']),
                              directive['field'])
        end
        [200, { 'Content-Type' => 'application/csv' }, flux_csv(directive, stored)]
      end

      def flux_csv(directive, stored)
        columns = %w[result table _start _stop _time _value _field _measurement]
        lines = [
          '#group,false,false,true,true,false,false,true,true',
          "#datatype,string,long,dateTime:RFC3339,dateTime:RFC3339,dateTime:RFC3339," \
            "#{FLUX_TYPES.fetch(stored&.dig(:type) || directive['type'].to_sym)},string,string",
          '#default,_result,,,,,,,',
          ",#{columns.join(',')}"
        ]
        return lines.join("\n") + "\n" if stored.nil?

        time_ns = directive['time_ns']
        record_time = Time.at(time_ns / 1_000_000_000, time_ns % 1_000_000_000, :nanosecond, in: 'UTC')
        lines << ",,0,1970-01-01T00:00:00Z,#{rfc3339(Time.now.utc)}," \
                 "#{rfc3339(record_time)}," \
                 "#{encode_value(stored)},#{csv_field(directive['field'])}," \
                 "#{csv_field(directive['measurement'])}"
        lines.join("\n") + "\n"
      end

      private

      def encode_value(stored)
        case stored[:type]
        when :string then csv_field(stored[:value])
        when :boolean then stored[:value] ? 'true' : 'false'
        when :integer, :unsigned then stored[:value].to_i.to_s
        when :float then stored[:value].to_f.to_s
        else stored[:value].to_s
        end
      end

      def csv_field(value)
        '"' + value.to_s.gsub('"', '""') + '"'
      end

      def rfc3339(time)
        time.utc.strftime('%Y-%m-%dT%H:%M:%S.%9NZ')
      end
    end
  end
end
