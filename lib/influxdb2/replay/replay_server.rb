# frozen_string_literal: true

require 'socket'
require_relative 'replay_endpoint'

module InfluxDB2
  module Replay
    # Optional TCP transport for ReplayEndpoint. It speaks just enough
    # HTTP/1.1 for the stock influxdb-client Ruby gem and delegates every
    # decision to the transport-free ReplayEndpoint.
    #
    # Sandboxed environments that forbid bind(2) can drive ReplayEndpoint
    # directly (or through WebMock) instead of starting this server.
    class ReplayServer
      def initialize(host: '127.0.0.1', port: 0, resolver: ShardResolver.new([]),
                     endpoint: ReplayEndpoint.new(resolver: resolver))
        @host = host
        @port = port
        @endpoint = endpoint
        @socket = nil
        @thread = nil
      end

      attr_reader :port, :requests

      def start
        @socket = TCPServer.new(@host, @port)
        @port = @socket.addr[1]
        @thread = Thread.new { accept_loop }
        self
      end

      def stop
        @thread&.kill
        @socket&.close
      end

      def url
        "http://#{@host}:#{@port}"
      end

      private

      def accept_loop
        loop do
          client = @socket.accept
          Thread.new(client) { |connection| handle(connection) }
        rescue IOError
          break
        end
      end

      def handle(connection)
        request_line = connection.gets
        return connection.close unless request_line

        method, target, = request_line.split(' ')
        headers = read_headers(connection)
        body = read_body(connection, headers)
        status, response_headers, response_body =
          @endpoint.call(method: method, uri: target, body: body, headers: headers)
        write_simple(connection, status, response_headers, response_body)
      ensure
        connection.close
      end

      def read_headers(connection)
        headers = {}
        while (line = connection.gets)
          line = line.strip
          break if line.empty?

          name, value = line.split(':', 2)
          headers[name.downcase] = value&.strip
        end
        headers
      end

      def read_body(connection, headers)
        length = headers['content-length'].to_i
        length.zero? ? '' : connection.read(length)
      end

      def write_simple(connection, status, headers, body)
        text = body.to_s
        reason = RackUtils.status_name(status)
        connection.write("HTTP/1.1 #{status} #{reason}\r\n")
        connection.write("Content-Length: #{text.bytesize}\r\n")
        headers.each { |name, value| connection.write("#{name}: #{value}\r\n") }
        connection.write("Connection: close\r\n\r\n")
        connection.write(text)
      end

      # Tiny mapping so this file needs no Rack dependency.
      module RackUtils
        REASONS = { 200 => 'OK', 204 => 'No Content', 400 => 'Bad Request',
                    404 => 'Not Found', 500 => 'Internal Server Error' }.freeze

        def self.status_name(status)
          REASONS.fetch(status, 'OK')
        end
      end
    end
  end
end
