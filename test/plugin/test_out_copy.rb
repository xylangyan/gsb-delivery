require_relative '../helper'
require 'fluent/test/driver/multi_output'
require 'fluent/plugin/out_copy'
require 'fluent/event'
require 'flexmock/test_unit'

class CopyOutputTest < Test::Unit::TestCase
  include FlexMock::TestCase

  class << self
    def startup
      $LOAD_PATH.unshift File.expand_path(File.join(File.dirname(__FILE__), '..', 'scripts'))
      require 'fluent/plugin/out_test'
      require 'fluent/plugin/out_test2'
    end

    def shutdown
      $LOAD_PATH.shift
    end
  end

  def setup
    Fluent::Test.setup
  end

  CONFIG = %[
    <store>
      @type test
      name c0
    </store>
    <store>
      @type test2
      name c1
    </store>
    <store>
      @type test
      name c2
    </store>
  ]

  def create_driver(conf = CONFIG)
    Fluent::Test::Driver::MultiOutput.new(Fluent::Plugin::CopyOutput).configure(conf)
  end

  def test_configure
    d = create_driver

    outputs = d.instance.outputs
    assert_equal 3, outputs.size
    assert_equal Fluent::Plugin::TestOutput, outputs[0].class
    assert_equal Fluent::Plugin::Test2Output, outputs[1].class
    assert_equal Fluent::Plugin::TestOutput, outputs[2].class
    assert_equal "c0", outputs[0].name
    assert_equal "c1", outputs[1].name
    assert_equal "c2", outputs[2].name
    assert_false d.instance.deep_copy
    assert_equal :no_copy, d.instance.copy_mode
  end

  ERRORNEOUS_IGNORE_IF_PREV_SUCCESS_CONFIG = %[
    <store ignore_if_prev_success ignore_error>
      @type test
      name c0
    </store>
    <store ignore_if_prev_success ignore_error>
      @type test
      name c1
    </store>
    <store ignore_if_prev_success>
      @type test
      name c2
    </store>
  ]
  def test_configure_with_errorneus_ignore_if_prev_success
    assert_raise(Fluent::ConfigError) do
      create_driver(ERRORNEOUS_IGNORE_IF_PREV_SUCCESS_CONFIG)
    end
  end

  ALL_IGNORE_ERROR_WITHOUT_IGNORE_IF_PREV_SUCCESS_CONFIG = %[
    @log_level info
    <store ignore_error>
      @type test
      name c0
    </store>
    <store ignore_error>
      @type test
      name c1
    </store>
    <store ignore_error>
      @type test
      name c2
    </store>
  ]
  def test_configure_all_ignore_errors_without_ignore_if_prev_success
    d = create_driver(ALL_IGNORE_ERROR_WITHOUT_IGNORE_IF_PREV_SUCCESS_CONFIG)
    expected = /ignore_errors are specified in all <store>, but ignore_if_prev_success is not specified./
    matches = d.logs.grep(expected)
    assert_equal(1, matches.length, "Logs do not contain '#{expected}' '#{d.logs}'")
  end

  def test_configure_with_deep_copy_and_use_shallow_copy_mode
    d = create_driver(%[
      deep_copy true
      <store>
        @type test
        name c0
      </store>
    ])

    outputs = d.instance.outputs
    assert_equal 1, outputs.size
    assert_equal Fluent::Plugin::TestOutput, outputs[0].class
    assert_equal "c0", outputs[0].name
    assert_true d.instance.deep_copy
    assert_equal :shallow, d.instance.copy_mode
  end

  def test_feed_events
    d = create_driver

    assert !d.instance.outputs[0].has_router?
    assert_not_nil d.instance.outputs[1].router
    assert !d.instance.outputs[2].has_router?

    time = event_time("2011-01-02 13:14:15 UTC")
    d.run(default_tag: 'test') do
      d.feed(time, {"a" => 1})
      d.feed(time, {"a" => 2})
    end

    d.instance.outputs.each {|o|
      assert_equal [ [time, {"a"=>1}], [time, {"a"=>2}] ], o.events
    }
  end

  def test_msgpack_unpacker_cache_bug_for_msgpack_event_stream
    d = create_driver

    time = event_time("2011-01-02 13:14:15 UTC")
    source = Fluent::ArrayEventStream.new([ [time, {"a" => 1}], [time, {"a" => 2}] ])
    es = Fluent::MessagePackEventStream.new(source.to_msgpack_stream)

    d.run(default_tag: 'test') do
      d.feed(es)
    end

    d.instance.outputs.each { |o|
      assert_equal [ [time, {"a"=>1}], [time, {"a"=>2}] ], o.events
    }
  end

  def create_event_test_driver(copy_mode = 'no_copy')
    config = %[
      copy_mode #{copy_mode}
      <store>
        @type test
        name output1
      </store>
      <store>
        @type test
        name output2
      </store>
    ]

    d = Fluent::Test::Driver::MultiOutput.new(Fluent::Plugin::CopyOutput).configure(config)
    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      es.each do |time, record|
        record['foo'] = 'bar'
      end
      super(tag, es)
    end
    d
  end

  time = event_time("2013-05-26 06:37:22 UTC")
  gen_multi_es = Proc.new {
    es = Fluent::MultiEventStream.new
    es.add(time, {"a" => 1, "nest" => {'k' => 'v'}})
    es.add(time, {"b" => 1, "nest" => {'k' => 'v'}})
    es
  }

  data(
    "OneEventStream without copy" => ['no_copy', Fluent::OneEventStream.new(time, {"a" => 1, "nest" => {'k' => 'v'}})],
    "OneEventStream with shallow" => ['shallow', Fluent::OneEventStream.new(time, {"a" => 1, "nest" => {'k' => 'v'}})],
    "OneEventStream with marshal" => ['marshal', Fluent::OneEventStream.new(time, {"a" => 1, "nest" => {'k' => 'v'}})],
    "OneEventStream with deep"    => ['deep',    Fluent::OneEventStream.new(time, {"a" => 1, "nest" => {'k' => 'v'}})],
    "ArrayEventStream without copy" => ['no_copy', Fluent::ArrayEventStream.new([[time, {"a" => 1, "nest" => {'k' => 'v'}}], [time, {"b" => 2, "nest" => {'k' => 'v'}}]])],
    "ArrayEventStream with shallow" => ['shallow', Fluent::ArrayEventStream.new([[time, {"a" => 1, "nest" => {'k' => 'v'}}], [time, {"b" => 2, "nest" => {'k' => 'v'}}]])],
    "ArrayEventStream with marshal" => ['marshal', Fluent::ArrayEventStream.new([[time, {"a" => 1, "nest" => {'k' => 'v'}}], [time, {"b" => 2, "nest" => {'k' => 'v'}}]])],
    "ArrayEventStream with deep"    => ['deep',    Fluent::ArrayEventStream.new([[time, {"a" => 1, "nest" => {'k' => 'v'}}], [time, {"b" => 2, "nest" => {'k' => 'v'}}]])],
    "MultiEventStream without copy" => ['no_copy', gen_multi_es.call],
    "MultiEventStream with shallow" => ['shallow', gen_multi_es.call],
    "MultiEventStream with marshal" => ['marshal', gen_multi_es.call],
    "MultiEventStream with deep"    => ['deep',    gen_multi_es.call],
  )
  def test_copy_mode_with_event_streams(data)
    copy_mode, es = data

    d = create_event_test_driver(copy_mode)
    d.run(default_tag: 'test') do
      d.feed(es)
    end

    events = d.instance.outputs.map(&:events)

    if copy_mode != 'no_copy'
      events[0].each_with_index do |entry0, i|
        record0 = entry0.last
        record1 = events[1][i].last

        assert_not_equal record0.object_id, record1.object_id
        assert_equal "bar", record0["foo"]
        assert !record1.has_key?("foo")
        if copy_mode == 'shallow'
          assert_equal record0['nest'].object_id, record1['nest'].object_id
        else
          assert_not_equal record0['nest'].object_id, record1['nest'].object_id
        end
      end
    else
      events[0].each_with_index do |entry0, i|
        record0 = entry0.last
        record1 = events[1][i].last

        assert_equal record0.object_id, record1.object_id
        assert_equal "bar", record0["foo"]
        assert_equal "bar", record1["foo"]
        assert_equal record0['nest'].object_id, record1['nest'].object_id
      end
    end
  end

  IGNORE_ERROR_CONFIG = %[
    <store ignore_error>
      @type test
      name c0
    </store>
    <store ignore_error>
      @type test
      name c1
    </store>
    <store>
      @type test
      name c2
    </store>
  ]

  def test_ignore_error
    d = create_driver(IGNORE_ERROR_CONFIG)

    # override to raise an error
    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      raise ArgumentError, 'Failed'
    end

    time = Time.parse("2011-01-02 13:14:15 UTC").to_i
    assert_nothing_raised do
      d.run(default_tag: 'test') do
        d.feed(time, {"a"=>1})
      end
    end
  end

  IGNORE_IF_PREV_SUCCESS_CONFIG = %[
    <store ignore_error>
      @type test
      name c0
    </store>
    <store ignore_if_prev_success ignore_error>
      @type test
      name c1
    </store>
    <store ignore_if_prev_success>
      @type test
      name c2
    </store>
  ]

  def test_ignore_if_prev_success
    d = create_driver(IGNORE_IF_PREV_SUCCESS_CONFIG)

    # override to raise an error
    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      raise ArgumentError, 'Failed'
    end

    # check ingore_if_prev_success functionality:
    # 1. output 2 is succeeded.
    # 2. output 3 is not called.
    flexstub(d.instance.outputs[1]) do |output|
      output.should_receive(:process).once
    end
    flexstub(d.instance.outputs[2]) do |output|
      output.should_receive(:process).never
    end

    time = Time.parse("2011-01-02 13:14:15 UTC").to_i
    assert_nothing_raised do
      d.run(default_tag: 'test') do
        d.feed(time, {"a"=>1})
      end
    end
  end

  SELECTIVE_COPY_CONFIG = %[
    copy_mode selective
    <store ignore_error>
      @type test
      name qc1
      mutable_paths $.key_a[0]
    </store>
    <store>
      @type test
      name original
      read_only_paths $.raw
    </store>
    <store>
      @type test
      name qc2
      mutable_paths $.route
    </store>
  ]

  def build_selective_records
    shared_array = [{"mark1" => "old", "mark2" => "old"}]
    record = {
      "key_a" => shared_array,
      "key_b" => shared_array,
      "route" => [1, 2, 3],
      "raw" => "X" * 1000,
      "label" => "untouched",
    }
    separate_record = {
      "s1" => [{"mark" => "v"}],
      "s2" => [{"mark" => "v"}],
      "route" => [4, 5],
    }
    [record, separate_record]
  end

  def feed_selective_driver(d, records)
    time = event_time("2013-05-26 06:37:22 UTC")
    es = Fluent::MultiEventStream.new
    records.each { |record| es.add(time, record) }
    d.run(default_tag: 'test') do
      d.feed(es)
    end
  end

  def test_configure_selective_copy_mode
    d = create_driver(SELECTIVE_COPY_CONFIG)

    assert_equal :selective, d.instance.copy_mode
    specs = d.instance.store_path_specs
    assert_equal [["key_a", 0]], specs[0][:mutable].to_a
    assert_true specs[0][:read_only].empty?
    assert_true specs[1][:mutable].empty?
    assert_equal [["raw"]], specs[1][:read_only].to_a
    assert_equal [["route"]], specs[2][:mutable].to_a
  end

  def test_selective_copy_accepts_comma_separated_paths
    d = create_driver(%[
      copy_mode selective
      <store>
        @type test
        name c0
        mutable_paths $.a, $.b[0]
        read_only_paths $.raw, $.other
      </store>
    ])

    spec = d.instance.store_path_specs.first
    assert_equal [["a"], ["b", 0]], spec[:mutable].to_a
    assert_equal [["raw"], ["other"]], spec[:read_only].to_a
  end

  def test_selective_paths_require_selective_copy_mode
    assert_raise(Fluent::ConfigError) do
      create_driver(%[
        <store>
          @type test
          name c0
          mutable_paths $.a
        </store>
      ])
    end
  end

  def test_selective_copy_rejects_conflicting_mutable_and_read_only_paths
    assert_raise(Fluent::ConfigError) do
      create_driver(%[
        copy_mode selective
        <store>
          @type test
          name c0
          mutable_paths $.a
          read_only_paths $.a.b
        </store>
      ])
    end

    assert_raise(Fluent::ConfigError) do
      create_driver(%[
        copy_mode selective
        <store>
          @type test
          name c0
          mutable_paths $.a.b
          read_only_paths $.a
        </store>
      ])
    end
  end

  def test_selective_copy_rejects_invalid_path_syntax
    assert_raise(Fluent::ConfigError) do
      create_driver(%[
        copy_mode selective
        <store>
          @type test
          name c0
          mutable_paths $[x]
        </store>
      ])
    end
  end

  def test_selective_copy_isolates_mutable_subtree_while_keeping_aliases_and_shared_readonly
    d = create_driver(SELECTIVE_COPY_CONFIG)
    record, separate_record = build_selective_records
    original_raw = record["raw"]
    original_shared_array = record["key_a"]
    original_route = record["route"]

    qc1_seen = []
    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      es.each do |_time, r|
        if r["key_a"]
          r["key_a"][0]["mark1"] = "new"
          r["key_a"][0]["mark2"] = "new"
        end
        qc1_seen << r
      end
      raise ArgumentError, 'qc failure'
    end
    d.instance.outputs[2].define_singleton_method(:process) do |tag, es|
      es.each { |_time, r| r["route"] = [9] if r.key?("route") }
      super(tag, es)
    end

    feed_selective_driver(d, [record, separate_record])

    qc1_record, original_record, qc2_record = [
      qc1_seen.first,
      d.instance.outputs[1].records.first,
      d.instance.outputs[2].records.first,
    ]

    # The original store receives the unchanged record object itself.
    assert_same record, original_record
    # Stores that isolate a subtree get a rebuilt top-level record.
    assert_not_same record, qc1_record
    assert_not_same record, qc2_record

    # The first QC sees its own mutation of both marks, but the original store
    # keeps the old values through both keys.
    assert_equal "new", qc1_record["key_a"][0]["mark1"]
    assert_equal "new", qc1_record["key_a"][0]["mark2"]
    assert_equal "old", original_record["key_a"][0]["mark1"]
    assert_equal "old", original_record["key_b"][0]["mark2"]
    assert_not_same qc1_record["key_a"][0], original_record["key_a"][0]

    # Aliasing is preserved inside each branch: both keys still point at one array.
    assert_same qc1_record["key_a"], qc1_record["key_b"]
    assert_same original_record["key_a"], original_record["key_b"]
    assert_same original_shared_array, original_record["key_a"]

    # The large read-only raw text is shared by object identity across branches.
    assert_same original_raw, qc1_record["raw"]
    assert_same original_raw, original_record["raw"]
    assert_same original_raw, d.instance.outputs[2].records.first["raw"]

    # The second QC may replace its route array alone, disconnecting only that
    # reference; siblings and the other branch stay untouched and shared.
    assert_equal [9], qc2_record["route"]
    assert_equal [1, 2, 3], original_record["route"]
    assert_same original_route, original_record["route"]
    assert_not_same original_route, qc2_record["route"]
    assert_same original_record["key_a"], qc2_record["key_a"]
    assert_same qc2_record["key_a"], qc2_record["key_b"]

    # Equal-but-distinct arrays must not be merged while copying.
    separate_copy = d.instance.outputs[1].records.last
    assert_equal separate_copy["s1"], separate_copy["s2"]
    assert_not_same separate_copy["s1"], separate_copy["s2"]
    assert_same separate_record["s1"], separate_copy["s1"]

    # Every branch still receives every event, and the raised error was ignored.
    assert_equal 2, qc1_seen.size
    assert_equal 2, d.instance.outputs[1].events.size
    assert_equal 2, d.instance.outputs[2].events.size
    assert_true d.logs.any? { |log| log.include?("ignore emit error") }
  end

  def test_selective_copy_duplicates_mutable_string_but_shares_undeclared_strings
    d = create_driver(%[
      copy_mode selective
      <store>
        @type test
        name c0
        mutable_paths $.label
      </store>
      <store>
        @type test
        name c1
      </store>
    ])
    record = {"label" => "open", "raw" => "read-only"}
    original_label = record["label"]
    original_raw = record["raw"]

    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      es.each { |_time, r| r["label"].upcase! }
      super(tag, es)
    end

    time = event_time("2013-05-26 06:37:22 UTC")
    d.run(default_tag: 'test') { d.feed(time, record) }

    mutated = d.instance.outputs[0].records.first
    untouched = d.instance.outputs[1].records.first
    assert_equal "OPEN", mutated["label"]
    assert_equal "open", untouched["label"]
    assert_not_same original_label, mutated["label"]
    assert_same original_label, untouched["label"]
    assert_same original_raw, mutated["raw"]
  end

  def test_selective_copy_rebuilds_parent_when_mutable_path_is_immutable_scalar
    d = create_driver(%[
      copy_mode selective
      <store>
        @type test
        name c0
        mutable_paths $.n, $.flag
      </store>
      <store>
        @type test
        name c1
      </store>
    ])
    record = {"n" => 1, "flag" => true, "sibling" => "x"}
    original_sibling = record["sibling"]

    d.instance.outputs[0].define_singleton_method(:process) do |tag, es|
      es.each { |_time, r| r["n"] = 2; r["flag"] = false }
      super(tag, es)
    end

    time = event_time("2013-05-26 06:37:22 UTC")
    d.run(default_tag: 'test') { d.feed(time, record) }

    mutated = d.instance.outputs[0].records.first
    untouched = d.instance.outputs[1].records.first
    assert_equal 2, mutated["n"]
    assert_equal false, mutated["flag"]
    assert_equal 1, untouched["n"]
    assert_equal true, untouched["flag"]
    assert_not_same record, mutated
    assert_same record, untouched
    assert_same original_sibling, mutated["sibling"]
  end

  def test_selective_copy_shares_read_only_container_and_tolerates_missing_paths
    d = create_driver(%[
      copy_mode selective
      <store>
        @type test
        name c0
        mutable_paths $.x, $.missing
        read_only_paths $.container
      </store>
      <store>
        @type test
        name c1
      </store>
    ])
    container = {"k" => "v"}
    record = {"x" => {"deep" => 1}, "container" => container}

    time = event_time("2013-05-26 06:37:22 UTC")
    d.run(default_tag: 'test') { d.feed(time, record) }

    branch = d.instance.outputs[0].records.first
    original = d.instance.outputs[1].records.first
    assert_same container, branch["container"]
    assert_same container, original["container"]
    assert_not_same branch["x"], original["x"]
    assert_nil branch["missing"]
  end

  def test_selective_copy_delivers_equal_events_separately_and_traverses_stream_once
    d = create_driver(%[
      copy_mode selective
      <store>
        @type test
        name c0
        mutable_paths $.a
      </store>
      <store>
        @type test
        name c1
      </store>
    ])
    time = event_time("2013-05-26 06:37:22 UTC")
    base_es = Fluent::MultiEventStream.new
    base_es.add(time, {"a" => 1})
    base_es.add(time, {"a" => 1})

    counting_es = Class.new(Fluent::EventStream) do
      attr_reader :each_count

      def initialize(es)
        @es = es
        @each_count = 0
      end

      def each(&block)
        @each_count += 1
        @es.each(&block)
      end

      def repeatable?
        true
      end

      def size
        @es.size
      end
    end.new(base_es)

    d.run(default_tag: 'test') { d.feed(counting_es) }

    d.instance.outputs.each do |output|
      assert_equal 2, output.events.size
      first, second = output.records
      assert_equal first, second
      assert_not_same first, second
    end
    assert_equal 1, counting_es.each_count
  end

  def test_selective_copy_branch_starting_content_is_independent_of_store_order
    config = %[
      copy_mode selective
      <store>
        @type test
        name original
      </store>
      <store>
        @type test
        name qc
        mutable_paths $.route
      </store>
    ]
    d = create_driver(config)
    record, = build_selective_records
    d.instance.outputs[1].define_singleton_method(:process) do |tag, es|
      es.each { |_time, r| r["route"] = [9] }
      super(tag, es)
    end
    feed_selective_driver(d, [record])

    original_output = d.instance.outputs.find { |output| output.name == "original" }
    assert_equal [1, 2, 3], original_output.records.first["route"]
    assert_equal "old", original_output.records.first["key_a"][0]["mark1"]
  end

end

