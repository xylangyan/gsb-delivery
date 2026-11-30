# frozen_string_literal: true

require 'minitest/autorun'
require 'influxdb2/replay'

class ReplayEngineTest < Minitest::Test
  def setup
    resolver = InfluxDB2::Replay::ShardResolver.new([
      {
        'bucket' => 'b1', 'org' => 'o1',
        'intervals' => [
          { 'start_ns' => 1_000, 'stop_ns' => 2_000, 'id' => 's1' },
          { 'start_ns' => 2_000, 'stop_ns' => 3_000, 'id' => 's2' }
        ]
      }
    ])
    @engine = InfluxDB2::Replay::Engine.new(resolver: resolver)
  end

  def line(body, precision: 'ns', id: 'x', line_no: 1)
    InfluxDB2::Replay::BatchLine.new(batch_id: id, line_no: line_no, bucket: 'b1',
                                     org: 'o1', precision: precision, text: body)
  end

  def key(host, time_ns)
    InfluxDB2::Replay::PointKey.new({ 'host' => host }, time_ns)
  end

  def test_first_write_locks_field_type_and_rejects_conflicting_type
    first = @engine.apply(line('m,host=a v=1i 1500', id: 'A'))
    conflict = @engine.apply(line('m,host=b v=2.5 1600', id: 'B'))

    assert_equal ['v'], first.accepted_fields
    assert_equal [], first.rejected_fields
    assert_equal [], conflict.accepted_fields
    assert_equal ['v'], conflict.rejected_fields
    assert_equal :integer, @engine.field_type('b1', 'o1', 'm', 1500, 'v')
  end

  def test_rejected_float_does_not_block_later_integer_overwrite
    @engine.apply(line('m,host=a v=1i 1500', id: 'A'))
    @engine.apply(line('m,host=b v=2.5 1600', id: 'B'))
    overwrite = @engine.apply(line('m,host=a v=3i 1500', id: 'C'))

    assert_equal ['v'], overwrite.accepted_fields
    stored = @engine.point_value('b1', 'o1', 'm', key('a', 1500), 'v')
    assert_equal 3, stored[:value]
    assert_equal 'C', stored[:batch_id]
  end

  def test_partial_batch_keeps_earlier_accepted_line
    accepted = @engine.apply(line('m,host=c v=1i 1700', id: 'F', line_no: 1))
    rejected = @engine.apply(line('m,host=c v=1.5 1700', id: 'F', line_no: 2))

    assert_equal ['v'], accepted.accepted_fields
    assert_equal ['v'], rejected.rejected_fields
    stored = @engine.point_value('b1', 'o1', 'm', key('c', 1700), 'v')
    assert_equal 1, stored[:value]
    assert_equal 1, stored[:line_no]
  end

  def test_millisecond_and_nanosecond_precision_resolve_to_same_point
    ms_line = line('m,host=a v=7i 2', precision: 'ms', id: 'D')
    ns_line = line('m,host=a v=8i 2000000', precision: 'ns', id: 'E')

    @engine.apply(ms_line)
    @engine.apply(ns_line)

    assert_equal 2_000_000, ms_line.time_ns
    assert_equal ms_line.point_key, ns_line.point_key
    stored = @engine.point_value('b1', 'o1', 'm', key('a', 2_000_000), 'v')
    assert_equal 8, stored[:value]
    assert_equal 'E', stored[:batch_id]
  end

  def test_field_type_lock_is_scoped_per_shard
    @engine.apply(line('m,host=a v=1i 1500', id: 's1-write'))
    float_shard = @engine.apply(line('m,host=a v=2.5 2500', id: 's2-write'))

    assert_equal ['v'], float_shard.accepted_fields
    assert_equal :integer, @engine.field_type('b1', 'o1', 'm', 1500, 'v')
    assert_equal :float, @engine.field_type('b1', 'o1', 'm', 2500, 'v')
  end

  def test_updates_only_overwrite_fields_carried_by_the_line
    @engine.apply(line('m,host=a v=1i,note="first" 1500', id: 'A'))
    @engine.apply(line('m,host=a v=2i 1500', id: 'C'))

    point = @engine.point_value('b1', 'o1', 'm', key('a', 1500), 'v')
    note = @engine.point_value('b1', 'o1', 'm', key('a', 1500), 'note')
    assert_equal 2, point[:value]
    assert_equal 'first', note[:value]
  end
end
