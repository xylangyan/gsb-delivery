# frozen_string_literal: true

# Released under the MIT License.

require 'json'
require 'net/http'
require 'socket'
require 'uri'

require_relative 'preflight'

module Multipart
  module Post
    # Send preflighted volumes and track receipts.
    #
    # A volume is committed only after a matching, complete HTTP receipt has
    # been received.  A dropped connection after the body has been sent does
    # not commit the volume.  Re-sending the same volume is idempotent at the
    # receiving device and must not create a second stored copy.
    class UploadSession
      # The device's acknowledgement for one whole volume.
      #
      # It must identify both the batch and the whole-volume receipt number.
      # A receipt for another volume in the same batch is never accepted for
      # the current volume.
      class Receipt
        attr_reader :batch, :volume, :status

        def initialize(batch:, volume:, status: 200)
          @batch = batch.to_s
          @volume = Integer(volume)
          @status = Integer(status)
        end

        def success?
          (200..299).cover?(@status)
        end

        def self.from_response(response, expected_batch: nil, expected_volume: nil)
          response ||= {}

          unless response.respond_to?(:each_header) || response.is_a?(Hash)
            raise ArgumentError, "receipt response is not header-like"
          end

          headers = response.respond_to?(:each_header) ? response.to_hash : response
          status = response.respond_to?(:code) ? response.code : (header(headers, 'x-status') || 200)

          batch = header(headers, 'x-batch-id') ||
                  header(headers, 'x-batch') ||
                  header(headers, 'batch-id') ||
                  header(headers, 'batch')
          volume = header(headers, 'x-volume-number') ||
                   header(headers, 'x-volume') ||
                   header(headers, 'volume-number') ||
                   header(headers, 'volume')

          if batch.nil? || volume.nil?
            body = response.respond_to?(:body) ? response.body.to_s : ""
            batch ||= body[/\bbatch\s*[=:]\s*"?([^"\s,;]+)/i, 1]
            volume ||= body[/\bvolume\s*[=:]\s*"?([0-9]+)/i, 1]
          end

          batch ||= expected_batch
          volume ||= expected_volume

          if batch.nil? || volume.nil?
            raise DeliveryError.new("receipt does not identify a batch and a whole-volume number")
          end

          new(batch: batch, volume: volume, status: status)
        end

        def self.header(headers, name)
          headers.each do |key, value|
            return Array(value).first if key.to_s.downcase == name
          end

          nil
        end
      end

      class DeliveryError < StandardError
        attr_reader :volume

        def initialize(message, volume = nil)
          @volume = volume
          super(message)
        end
      end

      class ReceiptMismatch < DeliveryError
        attr_reader :receipt, :expected_batch, :expected_volume

        def initialize(receipt, expected_batch, expected_volume)
          @receipt = receipt
          @expected_batch = expected_batch
          @expected_volume = expected_volume
          super(
            "receipt for batch #{receipt.batch.inspect} volume #{receipt.volume} " \
            "does not match batch #{expected_batch.inspect} volume #{expected_volume}",
            expected_volume
          )
        end
      end

      attr_reader :preflight, :endpoint, :batch, :signed_volumes, :attempts, :retained

      # @param preflight [Preflight] batch to send (planned on first use)
      # @param endpoint [URI, String, nil] upload endpoint; optional when a
      #   transport is supplied
      # @param transport [#post] an object that takes a Volume and returns a
      #   receipt-like response; defaults to Net::HTTP
      def initialize(preflight, endpoint = nil, batch: nil, http: nil, transport: nil)
        @preflight = preflight
        @endpoint = endpoint && URI(endpoint.is_a?(URI) ? endpoint.to_s : endpoint.to_s)
        @batch = (batch || preflight.batch || "batch-#{object_id}").to_s
        @http = http
        @transport = transport
        @signed_volumes = {}
        @attempts = []
        @retained = []
      end

      def volumes
        @preflight.plan!.volumes
      end

      def signed?(volume_number)
        @signed_volumes.key?(volume_number)
      end

      def signed_volume_numbers
        @signed_volumes.keys.sort
      end

      def receipts
        @signed_volumes.dup
      end

      # Send all not-yet-signed volumes.
      #
      # +keep+ is the number of early volumes whose signed state is retained
      # for a later reconnect check.  A normal run clears that retained set;
      # after a dropped connection, use #reconnect or #resume! with the
      # device's whole-volume receipt numbers to re-check it.
      #
      # +resume_from+ is the first whole-volume receipt number the device will
      # assign to the first volume of this batch.  When it is omitted the
      # receiver's one-based volume number is used.
      def upload(keep: 2, resume_from: nil)
        @resume_from = resume_from.nil? ? nil : Integer(resume_from)
        @keep = keep
        @retained = []

        volumes.each do |volume|
          next if signed?(volume.number)

          retain(volume)
          receipt = deliver(volume)
          commit(volume, receipt)
        end

        self
      end

      # Reconnect after a dropped connection.
      #
      # +receipt_numbers+ are the whole-volume receipt numbers the device
      # reports as already committed.  A retained volume is signed only when
      # its corresponding number is present; a retained volume that the device
      # no longer reports is revoked.  Numbers for other volumes are ignored.
      def reconnect(receipt_numbers)
        numbers = Array(receipt_numbers).map {|number| Integer(number) }

        @retained.each do |volume_number|
          volume = volumes.find {|candidate| candidate.number == volume_number }
          next unless volume

          expected = device_number(volume)
          if numbers.include?(expected)
            @signed_volumes[volume_number] ||= Receipt.new(
              batch: @batch, volume: expected, status: 200
            )
          else
            @signed_volumes.delete(volume_number)
          end
        end

        self
      end
      # Re-send a retained volume that the device did not report as signed.
      # Volumes the device did confirm are skipped; a repeated volume must not
      # produce a second stored copy at the receiver.
      def resume!(receipt_numbers, keep: 2)
        @keep = keep
        reconnect(receipt_numbers)

        volumes.each do |volume|
          next if signed?(volume.number)

          retain(volume)
          receipt = deliver(volume)
          commit(volume, receipt)
        end

        self
      end

      private

      def retain(volume)
        keep = @keep
        return unless keep && @retained.size < keep
        return if @retained.include?(volume.number)

        @retained << volume.number
      end

      def device_number(volume)
        @resume_from ? @resume_from + volume.index : volume.index + 1
      end

      def commit(volume, receipt)
        if receipt.batch != @batch
          raise ReceiptMismatch.new(receipt, @batch, device_number(volume))
        end

        unless receipt.volume == device_number(volume)
          raise ReceiptMismatch.new(receipt, @batch, device_number(volume))
        end

        unless receipt.success?
          raise DeliveryError.new(
            "volume #{volume.number} was rejected with status #{receipt.status}",
            volume.number
          )
        end

        @signed_volumes[volume.number] = receipt
      end

      def deliver(volume)
        @attempts << volume.number

        if @transport
          response = @transport.post(volume, @batch)
        else
          response = http_post(volume)
        end

        Receipt.from_response(
          response,
          expected_batch: @batch,
          expected_volume: device_number(volume)
        )
      end

      def http_post(volume)
        raise DeliveryError.new("upload endpoint is not configured", volume.number) unless @endpoint

        request = Net::HTTP::Post.new(@endpoint.request_uri)
        request['Content-Type'] = volume.content_type
        request['Content-Length'] = volume.content_length.to_s
        request['X-Batch-Id'] = @batch
        request['X-Volume-Index'] = volume.number.to_s
        request.body = volume.body.b

        http = @http || Net::HTTP.new(@endpoint.host, @endpoint.port)
        started = false

        begin
          unless http.started?
            http.start
            started = true
          end

          http.request(request)
        ensure
          http.finish if started
        end
      end
    end

    # A real loopback HTTP receiving stand-in.
    #
    # It reads the request's actual Content-Length and only commits a volume
    # after the whole body has arrived.  Duplicate sends of the same
    # (batch, volume) return the original receipt without storing a second
    # copy.  When a volume number is in +drop_after_body+, the stand-in reads
    # and records the body but closes without the final receipt.  When it is in
    # +commit_without_receipt+, the body is committed but the receipt is lost,
    # modelling the "sent completely, final receipt missing" case.
    class LoopbackReceiver
      Request = Struct.new(
        :method, :path, :headers, :body, :batch, :volume, keyword_init: true
      ) do
        def content_type
          headers['content-type']
        end
      end

      attr_reader :requests, :committed, :port, :host

      def initialize(host: '127.0.0.1', port: 0, batch: nil, drop_after_body: [], commit_without_receipt: [], max_body_bytes: nil)
        @host = host
        @port = port
        @batch = batch
        @requests = []
        @committed = {}
        @drop_after_body = Array(drop_after_body)
        @commit_without_receipt = Array(commit_without_receipt)
        @max_body_bytes = max_body_bytes
        @lock = Mutex.new
        @server = TCPServer.new(@host, @port)
        @port = @server.addr[1]
        @thread = Thread.new { accept_loop }
        @thread.abort_on_exception = false
      end

      def uri(path = '/upload')
        URI::HTTP.build(host: @host, port: @port, path: path)
      end

      def stop
        @thread.kill if @thread
        @server.close unless @server.closed?
      end

      def bodies
        @requests.map {|request| request.body.b }
      end

      def committed_count
        @committed.size
      end

      def committed_bodies
        @committed.dup
      end

      private

      def accept_loop
        loop do
          socket = @server.accept
          begin
            handle(socket)
          rescue StandardError
            nil
          ensure
            socket.close unless socket.closed?
          end
        end
      rescue IOError, Errno::EBADF
        nil
      end

      def handle(socket)
        request_line = socket.gets
        return unless request_line

        method, target, = request_line.split(' ', 3)
        headers = read_headers(socket)

        length = headers['content-length']
        unless length
          write_response(socket, 411, "Length Required", {})
          return
        end

        if @max_body_bytes && length.to_i > @max_body_bytes
          write_response(socket, 413, 'Payload Too Large', {})
          return
        end

        body = read_exact(socket, length.to_i)
        # Short read: no commit and no receipt.
        return unless body

        batch = headers['x-batch-id'] || @batch || parse_field(body, 'batch')
        index = headers['x-volume-index']
        index = index ? index.to_i : @committed.size
        volume = index + 1

        if (declared = headers['x-volume-number']) && declared.to_i != volume
          write_response(socket, 409, 'Conflict', {})
          return
        end

        request = Request.new(
          method: method,
          path: target,
          headers: headers,
          body: body,
          batch: batch,
          volume: volume
        )

        if @drop_after_body.include?(index)
          @lock.synchronize { @requests << request }
          return
        end

        response_headers = {
          'X-Batch-Id' => batch.to_s,
          'X-Volume-Number' => volume.to_s,
          'Content-Type' => 'text/plain'
        }

        @lock.synchronize do
          @requests << request
          key = [batch.to_s, index]
          if !@committed.key?(key)
            @committed[key] = body
          elsif @committed[key] != body
            # Same volume number with different bytes is a conflict.  Do not
            # overwrite the original.
            write_response(socket, 409, 'Conflict', response_headers)
            return
          end
        end

        if @commit_without_receipt.include?(index)
          # Commit happened, but the final receipt is lost on the wire.
          return
        end

        write_response(socket, 200, 'OK', response_headers, "batch=#{batch} volume=#{volume}\n")
      end

      def read_headers(socket)
        headers = {}
        while (line = socket.gets)
          line = line.chomp
          break if line.empty?

          key, value = line.split(':', 2)
          headers[key.to_s.downcase] = value.to_s.strip
        end
        headers
      end

      def read_exact(socket, length)
        buffer = String.new
        buffer.b

        while buffer.bytesize < length
          chunk = socket.read(length - buffer.bytesize)
          return nil if chunk.nil? || chunk.empty?
          buffer << chunk
        end

        buffer
      end

      def parse_field(body, name)
        body[/\b#{name}\s*[=:]\s*"?([^"\s,;]+)/i, 1]
      end

      def write_response(socket, code, message, headers, body = nil)
        body ||= ""
        socket.write("HTTP/1.1 #{code} #{message}\r\n")
        headers.each do |key, value|
          socket.write("#{key}: #{value}\r\n")
        end
        socket.write("Content-Length: #{body.bytesize}\r\n")
        socket.write("Connection: close\r\n\r\n")
        socket.write(body)
      end
    end
  end
end
