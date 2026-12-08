# The MIT License
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

require_relative 'persistent_queue'
require_relative 'write_retry'

module InfluxDB2
  # Worker for handling write batching on top of a durable queue.
  #
  # Records are persisted to disk as soon as they are accepted and are removed
  # only once the request carrying them is acknowledged. A flush reads at most
  # +batch_size+ records into memory, groups them by destination and precision,
  # and sends one request per group, so retries never resend a confirmed body
  # and the peak memory stays independent of the queue depth. Records that fail
  # terminally are kept in a dead-letter log on disk instead of being dropped.
  class Worker
    def initialize(api_client, write_options)
      @api_client = api_client
      @write_options = write_options
      @queue = PersistentQueue.new(path: api_client.options[:queue_dir],
                                   segment_size: write_options.batch_size)
      @flush_mutex = Mutex.new

      @thread_flush = Thread.new do
        until api_client.closed
          sleep write_options.flush_interval.to_f / 1_000
          _flush
        end
      end
      @thread_flush.abort_on_exception = write_options.batch_abort_on_exception

      @thread_size = Thread.new do
        until api_client.closed
          _flush if @queue.pending >= write_options.batch_size
          sleep 0.01
        end
      end
      @thread_size.abort_on_exception = write_options.batch_abort_on_exception
    end

    attr_reader :queue

    def push(payload)
      if payload.respond_to?(:each)
        payload.each { |item| push(item) }
      else
        @queue.push(bucket: payload.key.bucket, org: payload.key.org,
                    precision: payload.key.precision, line: payload.data)
      end
    end

    def flush_all
      @flush_mutex.synchronize do
        _flush_once until @queue.empty?
      end
    end

    def close
      # A caller-provided queue directory is kept for replay; an auto-created
      # temporary one is removed now that the queue has been drained.
      @queue.cleanup!
    end

    private

    def _flush
      @flush_mutex.synchronize { _flush_once }
    end

    # Delivers one round of batches.
    def _flush_once
      entries = @queue.pop_batch(@write_options.batch_size)
      return if entries.empty?

      _group_entries(entries).each do |key, grouped|
        _deliver(key, grouped)
      end
    end

    def _group_entries(entries)
      grouped = {}
      entries.each do |entry|
        key = WriteApi::BatchItemKey.new(entry.bucket, entry.org, entry.precision)
        (grouped[key] ||= []) << entry
      end
      grouped
    end

    def _deliver(key, entries)
      write_retry = WriteRetry.new(
        api_client: @api_client,
        max_retries: @write_options.max_retries,
        exponential_base: @write_options.exponential_base,
        retry_interval: @write_options.retry_interval,
        max_retry_delay: @write_options.max_retry_delay,
        max_retry_time: @write_options.max_retry_time
      )

      if @write_options.jitter_interval > 0
        jitter_delay = (@write_options.jitter_interval.to_f / 1_000) * rand
        sleep jitter_delay
      end

      body = entries.map(&:line).join("\n")
      write_retry.retry do
        @api_client.write_raw(body, precision: key.precision, bucket: key.bucket, org: key.org)
      end
      @queue.ack(entries)
    rescue InfluxError => e
      # Preserve the exact request body on disk and take the records out of the
      # deliverable set, so the failure neither loses data nor blocks draining.
      @queue.dead_letter(entries)
      raise e if @write_options.batch_abort_on_exception

      @api_client.log(:error, "Records moved to the dead-letter log: #{e.message}")
    end
  end
end
