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

require 'test_helper'
require 'objspace'

# In-process stand-in for an InfluxDB write endpoint. It answers the write
# route through WebMock and exposes every request the client really signed -
# including attempts that ended in a connection error - together with the
# precision query parameter and the exact request body, so acceptance checks
# query the actual received traffic rather than client-side state.
class WriteServerDouble
  SignedRequest = Struct.new(:precision, :bucket, :org, :body, :lines)

  def self.requests
    WebMock::RequestRegistry.instance.executed_requests
                      .select { |request| request.uri.to_s.include?('/api/v2/write') }
                      .map do |request|
      params = URI.decode_www_form(request.uri.query.to_s).to_h
      body = request.body.to_s
      SignedRequest.new(
        params['precision'],
        params['bucket'],
        params['org'],
        body,
        body.split("\n")
      )
    end
  end

  def self.stub_responses(responses)
    stub = WebMock.stub_request(:post, %r{/api/v2/write})
    responses.each do |response|
      stub = if response.is_a?(Class) && response <= Exception
               stub.to_raise(response)
             else
               stub.to_return(response)
             end
    end
  end

  def self.line_delivery_counts
    counts = Hash.new(0)
    requests.each { |request| request.lines.each { |line| counts[line] += 1 } }
    counts
  end
end

class TimestampScaleTest < MiniTest::Test
  def test_negative_epoch_uses_integer_arithmetic_on_every_scale
    whole_second = Time.at(-1, in: 'UTC')

    ns = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(whole_second, InfluxDB2::WritePrecision::NANOSECOND)
    us = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(whole_second, InfluxDB2::WritePrecision::MICROSECOND)
    ms = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(whole_second, InfluxDB2::WritePrecision::MILLISECOND)
    s = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(whole_second, InfluxDB2::WritePrecision::SECOND)

    assert_equal 'm v=1i -1000000000', ns.to_line_protocol
    assert_equal 'm v=1i -1000000', us.to_line_protocol
    assert_equal 'm v=1i -1000', ms.to_line_protocol
    assert_equal 'm v=1i -1', s.to_line_protocol
  end

  def test_negative_epoch_keeps_fractional_sub_second_part
    fractional = Time.at(-1, 500_000_000, :nanosecond, in: 'UTC')

    ns = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(fractional, InfluxDB2::WritePrecision::NANOSECOND)
    us = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(fractional, InfluxDB2::WritePrecision::MICROSECOND)
    ms = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(fractional, InfluxDB2::WritePrecision::MILLISECOND)

    assert_equal 'm v=1i -500000000', ns.to_line_protocol
    assert_equal 'm v=1i -500000', us.to_line_protocol
    assert_equal 'm v=1i -500', ms.to_line_protocol
  end

  def test_nanosecond_boundary_preserves_all_digits
    time = Time.at(1_698_796_800, 123_456_789, :nanosecond, in: 'UTC')

    point = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(time, InfluxDB2::WritePrecision::NANOSECOND)

    assert_equal 'm v=1i 1698796800123456789', point.to_line_protocol
  end
end

class SynchronousPrecisionTest < MiniTest::Test
  def setup
    WebMock.disable_net_connect!
    stub_request(:post, %r{/api/v2/write}).to_return(status: 204)
    @client = InfluxDB2::Client.new('http://localhost:8086', 'my-token',
                                    bucket: 'my-bucket', org: 'my-org',
                                    precision: InfluxDB2::WritePrecision::NANOSECOND,
                                    use_ssl: false, logger: nil)
  end

  def teardown
    @client.close!
    WebMock.reset!
  end

  def test_mixed_precisions_split_into_one_request_per_precision
    ns_point = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(111, InfluxDB2::WritePrecision::NANOSECOND)
    ms_point = InfluxDB2::Point.new(name: 'm').add_field('v', 2).time(222, InfluxDB2::WritePrecision::MILLISECOND)
    s_point = InfluxDB2::Point.new(name: 'm').add_field('v', 3).time(333, InfluxDB2::WritePrecision::SECOND)

    @client.create_write_api.write(data: [ns_point, ms_point, s_point])

    requests = WriteServerDouble.requests
    assert_equal 3, requests.size
    assert_equal %w[ms ns s], requests.map(&:precision).sort

    by_precision = requests.to_h { |request| [request.precision, request.lines] }
    assert_equal [ns_point.to_line_protocol], by_precision['ns']
    assert_equal [ms_point.to_line_protocol], by_precision['ms']
    assert_equal [s_point.to_line_protocol], by_precision['s']
  end

  def test_shared_precision_still_uses_a_single_request
    first = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(100, InfluxDB2::WritePrecision::MILLISECOND)
    second = InfluxDB2::Point.new(name: 'm').add_field('v', 2).time(100, InfluxDB2::WritePrecision::MILLISECOND)

    @client.create_write_api.write(data: [first, second])

    requests = WriteServerDouble.requests
    assert_equal 1, requests.size
    assert_equal 'ms', requests.first.precision
    assert_equal [first.to_line_protocol, second.to_line_protocol], requests.first.lines
  end

  def test_single_point_usage_remains_one_matching_request
    point = InfluxDB2::Point.new(name: 'm').add_field('v', 1).time(42, InfluxDB2::WritePrecision::MICROSECOND)

    @client.create_write_api.write(data: point)

    requests = WriteServerDouble.requests
    assert_equal 1, requests.size
    assert_equal 'us', requests.first.precision
    assert_equal point.to_line_protocol, requests.first.body
  end
end

class PersistentQueueTest < MiniTest::Test
  def setup
    @dir = File.join(Dir.pwd, "tmp-queue-#{Process.pid}-#{object_id}")
    FileUtils.rm_rf(@dir)
  end

  def teardown
    FileUtils.rm_rf(@dir) if File.exist?(@dir)
  end

  def test_persists_and_recovers_records_from_disk
    queue = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 2)
    queue.push(bucket: 'b', org: 'o', precision: 'ns', line: 'm v=1i 1')
    queue.push(bucket: 'b', org: 'o', precision: 'ms', line: 'm v=2i 2')
    queue.close

    recovered = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 2)
    assert_equal 2, recovered.pending

    entries = recovered.pop_batch(10)
    assert_equal %w[ns ms], entries.map(&:precision)
    assert_equal ['m v=1i 1', 'm v=2i 2'], entries.map(&:line)
    recovered.close
  end

  def test_confirmed_records_are_never_redelivered
    queue = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 100)
    10.times { |i| queue.push(bucket: 'b', org: 'o', precision: 'ns', line: "m v=#{i}i #{i}") }

    first_batch = queue.pop_batch(4)
    queue.ack(first_batch)

    second_batch = queue.pop_batch(4)
    assert_equal (4..7).to_a, second_batch.map { |entry| entry.line[/v=(\d+)i/, 1].to_i }

    later = queue.pop_batch(10).map(&:line)
    refute later.any? { |line| first_batch.map(&:line).include?(line) }
    queue.close
  end

  def test_unacked_batch_is_replayed_with_the_same_body
    queue = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 100)
    6.times { |i| queue.push(bucket: 'b', org: 'o', precision: 'ns', line: "m v=#{i}i #{i}") }

    acked = queue.pop_batch(3)
    queue.ack(acked)

    failed = queue.pop_batch(3)
    replayed = queue.pop_batch(3)

    assert_equal failed.map(&:line), replayed.map(&:line)
    assert_equal failed.map(&:index), replayed.map(&:index)
    queue.close
  end

  def test_dead_lettered_records_remain_on_disk_for_replay
    queue = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 1)
    queue.push(bucket: 'b', org: 'o', precision: 'ns', line: 'good v=1i 1')
    queue.push(bucket: 'b', org: 'o', precision: 'ms', line: 'poison v=2i 2')

    batch = queue.pop_batch(2)
    queue.ack([batch.first])
    queue.dead_letter([batch.last])

    assert_equal 0, queue.pending
    assert_empty queue.pop_batch(10)

    replayed = InfluxDB2::PersistentQueue.replay(@dir)
    assert_equal 1, replayed.size
    assert_equal 'poison v=2i 2', replayed.first['d']
    assert_equal 'ms', replayed.first['p']
    queue.close
  end

  def test_hundred_thousand_points_stay_under_memory_limit_and_never_duplicate_acks
    queue = InfluxDB2::PersistentQueue.new(path: @dir, segment_size: 1_000)
    GC.start
    baseline = ObjectSpace.memsize_of_all
    peak = baseline
    sampler = Thread.new { loop { peak = [peak, ObjectSpace.memsize_of_all].max; sleep 0.01 } }

    100_000.times do |i|
      queue.push(bucket: 'b', org: 'o', precision: 'ns', line: "m,id=#{i} v=#{i}i #{i}")
    end
    assert_equal 100_000, queue.pending

    deliveries = Hash.new(0)
    failed_lines = nil
    drain = lambda do
      loop do
        entries = queue.pop_batch(1_000)
        break if entries.empty?

        entries.each { |entry| deliveries[entry.line] += 1 }
        if failed_lines.nil? && entries.first.line.include?('id=1000 ')
          failed_lines = entries.map(&:line)
          break
        end
        queue.ack(entries)
      end
    end
    drain.call

    # The connection dropped before the batch was acknowledged, so the exact
    # same batch is redelivered from disk.
    redelivered = queue.pop_batch(1_000).map(&:line)
    assert_equal failed_lines, redelivered
    redelivered.each { |line| deliveries[line] += 1 }
    queue.ack(queue.pop_batch(1_000))
    drain.call

    sampler.kill
    assert_equal 100_000, deliveries.size
    assert_equal 1, deliveries.values.min
    assert_equal failed_lines.sort, deliveries.select { |_, count| count == 2 }.keys.sort
    assert_operator(peak - baseline, :<, 64 * 1024 * 1024)
    assert_equal 0, queue.pending
    assert_empty Dir.glob(File.join(@dir, '*'))
    queue.close
  end
end

class DurableWorkerTest < MiniTest::Test
  def setup
    WebMock.disable_net_connect!
    @dir = File.join(Dir.pwd, "tmp-worker-#{Process.pid}-#{object_id}")
    FileUtils.rm_rf(@dir)
    @client = InfluxDB2::Client.new('http://localhost:8086', 'my-token',
                                    bucket: 'my-bucket', org: 'my-org',
                                    precision: InfluxDB2::WritePrecision::NANOSECOND,
                                    use_ssl: false, logger: nil, queue_dir: @dir)
  end

  def teardown
    @client.close!
    WebMock.reset!
    FileUtils.rm_rf(@dir) if File.exist?(@dir)
  end

  def write_options(overrides = {})
    InfluxDB2::WriteOptions.new(**{ write_type: InfluxDB2::WriteType::BATCHING,
                                    batch_size: 2, flush_interval: 5_000,
                                    retry_interval: 50, max_retries: 3,
                                    max_retry_delay: 1_000, exponential_base: 1 }.merge(overrides))
  end

  def test_partial_ack_then_disconnect_never_resends_confirmed_body
    WriteServerDouble.stub_responses([
      { status: 204 },
      Errno::ECONNREFUSED,
      Errno::ECONNREFUSED,
      { status: 204 }
    ])

    api = @client.create_write_api(write_options: write_options)
    api.write(data: ['m v=1i 1', 'm v=2i 2', 'm v=3i 3', 'm v=4i 4'])
    @client.close!

    counts = WriteServerDouble.line_delivery_counts
    assert_equal 1, counts['m v=1i 1']
    assert_equal 1, counts['m v=2i 2']
    assert_equal 3, counts['m v=3i 3']
    assert_equal 3, counts['m v=4i 4']
    assert_empty Dir.glob(File.join(@dir, '*'))
  end

  def test_redelivery_keeps_same_timestamp_for_distinct_points
    WriteServerDouble.stub_responses([
      Errno::ECONNREFUSED,
      { status: 204 }
    ])

    first = InfluxDB2::Point.new(name: 'm').add_tag('id', 'a').add_field('v', 1)
                         .time(99, InfluxDB2::WritePrecision::NANOSECOND)
    second = InfluxDB2::Point.new(name: 'm').add_tag('id', 'b').add_field('v', 2)
                          .time(99, InfluxDB2::WritePrecision::NANOSECOND)

    api = @client.create_write_api(write_options: write_options(batch_size: 10))
    api.write(data: [first, second])
    @client.close!

    requests = WriteServerDouble.requests
    assert_equal 2, requests.size
    assert_equal requests.first.body, requests.last.body
    assert_equal 2, WriteServerDouble.line_delivery_counts[first.to_line_protocol]
    assert_equal 2, WriteServerDouble.line_delivery_counts[second.to_line_protocol]
  end

  def test_terminal_failure_is_dead_lettered_and_replayable_from_the_real_body
    WriteServerDouble.stub_responses([
      { status: 400, headers: { 'X-Platform-Error-Code' => 'invalid' }, body: 'unable to parse' }
    ])

    api = @client.create_write_api(write_options: write_options(max_retries: 1))
    api.write(data: ['m v=1i 1'])
    @client.close!

    assert_equal 1, WriteServerDouble.requests.size
    replayed = InfluxDB2::PersistentQueue.replay(@dir)
    assert_equal 1, replayed.size
    assert_equal 'm v=1i 1', replayed.first['d']
    assert_equal 'ns', replayed.first['p']
  end
end
