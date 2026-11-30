# frozen_string_literal: true

require 'json'
require 'tmpdir'

module ReplayFixtures
  def self.archive_path(overrides = {})
    Dir.mktmpdir('replay-archive') do |dir|
      path = File.join(dir, 'archive.json')
      File.write(path, JSON.generate(build(overrides)))
      yield path
    end
  end

  def self.build(overrides)
    {
      'defaults' => { 'bucket' => 'b1', 'org' => 'o1', 'precision' => 'ns' },
      'byte_budget' => overrides[:byte_budget] || 10_000,
      'shard_boundaries' => [
        {
          'bucket' => 'b1', 'org' => 'o1',
          'intervals' => [
            { 'start_ns' => 1_000, 'stop_ns' => 2_000, 'id' => 's1' },
            { 'start_ns' => 2_000, 'stop_ns' => 3_000, 'id' => 's2' }
          ]
        }
      ],
      'batches' => overrides.fetch(:batches, default_batches),
      'checkpoints' => overrides.fetch(:checkpoints, default_checkpoints),
      'receipts' => overrides.fetch(:receipts, default_receipts)
    }
  end

  def self.default_batches
    [
      {
        'id' => 'A',
        'body' => "m,host=a v=1i 1500"
      },
      {
        'id' => 'A2',
        'body' => "m,host=z v=0i 1500\nm,host=z temp=9i 1500"
      },
      {
        'id' => 'B',
        'body' => "m,host=b v=2.5 1600"
      },
      {
        'id' => 'C',
        'body' => "m,host=a v=3i 1500"
      },
      {
        'id' => 'D',
        'precision' => 'ms',
        'body' => "m,host=a v=7i 2"
      },
      {
        'id' => 'E',
        'body' => "m,host=a v=8i 2000000"
      },
      {
        'id' => 'F',
        'body' => "m,host=c v=1i 1700\nm,host=c v=1.5 1700"
      },
      {
        'id' => 'G',
        'body' => "noise x=1i 1500"
      }
    ]
  end

  def self.default_checkpoints
    [
      checkpoint('m', { 'host' => 'a' }, 1500, 'v', 'integer', 3),
      checkpoint('m', { 'host' => 'c' }, 1700, 'v', 'integer', 1),
      checkpoint('m', { 'host' => 'z' }, 1500, 'temp', 'integer', 9),
      checkpoint('m', { 'host' => 'a' }, 2_000_000, 'v', 'integer', 8)
    ]
  end

  def self.default_receipts
    [
      { 'batch_id' => 'B', 'line_no' => 1, 'expect' => 'rejected' },
      { 'batch_id' => 'F', 'line_no' => 2, 'expect' => 'rejected' }
    ]
  end

  def self.checkpoint(measurement, tags, time_ns, field, type, value)
    {
      'bucket' => 'b1', 'org' => 'o1', 'measurement' => measurement,
      'tags' => tags, 'time_ns' => time_ns, 'field' => field,
      'type' => type, 'value' => value
    }
  end
end
