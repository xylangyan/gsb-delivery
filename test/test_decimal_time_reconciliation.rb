require_relative 'helper'
require 'fluent/time'
require 'fluent/plugin_helper/extract'

class DecimalTimeReconciliationTest < Test::Unit::TestCase
  SIGNED_SAMPLE = '-1.500000000'.freeze
  EARLY_WINDOW = -2
  LATE_WINDOW = -1
  NANOSECOND = 1_000_000_000

  class DummyTimeParser
    include Fluent::Configurable
    include Fluent::TimeMixin::Parser
  end

  class DummyTimeFormatter
    include Fluent::Configurable
    include Fluent::TimeMixin::Formatter
  end

  class DummyExtract < Fluent::Plugin::TestBase
    helpers :extract
  end

  setup do
    Fluent::Test.setup
    @old_parser = Fluent::NumericTimeParser.new(:float)
    @decimal_parser = Fluent::NumericTimeParser.new(:decimal)
    @decimal_formatter = Fluent::NumericTimeFormatter.new(:decimal)
    @old_formatter = Fluent::NumericTimeFormatter.new(:float)
  end

  teardown do
    @extract_dummy&.stop unless @extract_dummy&.stopped?
    @extract_dummy&.shutdown unless @extract_dummy&.shutdown?
    @extract_dummy&.close unless @extract_dummy&.closed?
    @extract_dummy&.terminate unless @extract_dummy&.terminated?
  end

  test 'decimal parser uses signed mathematical normalization without floating point' do
    cases = [
      [SIGNED_SAMPLE, -2, 500_000_000],
      ['-0.000000001', -1, 999_999_999],
      ['-1.000000001', -2, 999_999_999],
      ['1700000000.123456789', 1_700_000_000, 123_456_789],
      ['9999999999.000000001', 9_999_999_999, 1],
      ['-1.500000000000', -2, 500_000_000],
      ['1.1234567890', 1, 123_456_789],
      ['+1700000000.123456789', 1_700_000_000, 123_456_789]
    ]

    cases.each do |source, expected_sec, expected_nsec|
      actual = @decimal_parser.parse(source)
      assert_equal_event_time(Fluent::EventTime.new(expected_sec, expected_nsec), actual, source)
    end
  end

  test 'default float parser keeps the old seconds-field and nanosecond-field behavior' do
    assert_equal_event_time(Fluent::EventTime.new(-1, 500_000_000), @old_parser.parse(SIGNED_SAMPLE))
    assert_equal(SIGNED_SAMPLE, @old_formatter.format(Fluent::EventTime.new(-1, 500_000_000)))
    assert_equal_event_time(Fluent::EventTime.new(0, 0), @old_parser.parse('0.0000000001'))
  end

  test 'decimal formatter writes canonical signed decimal seconds and round-trips' do
    write_cases = [
      [Fluent::EventTime.new(-2, 500_000_000), '-1.500000000'],
      [Fluent::EventTime.new(-1, 999_999_999), '-0.000000001'],
      [Fluent::EventTime.new(-2, 999_999_999), '-1.000000001'],
      [Fluent::EventTime.new(0, 1), '0.000000001'],
      [Fluent::EventTime.new(1_700_000_000, 123_456_789), '1700000000.123456789'],
      [Fluent::EventTime.new(9_999_999_999, 1), '9999999999.000000001']
    ]

    write_cases.each do |time, expected|
      written = @decimal_formatter.format(time)
      assert_equal(expected, written)
      assert_equal_event_time(time, @decimal_parser.parse(written), written)
    end
  end

  test 'decimal parser rejects more than nine fractional digits with a nonzero tail' do
    invalid_sources = [
      '',
      'bad',
      '-',
      '+',
      '.',
      '1e3',
      '1.2.3',
      '1.12345678901',
      '-0.0000000001',
      '1.23456789001',
      '1700000000.12345678901'
    ]

    invalid_sources.each do |source|
      assert_raise(Fluent::TimeParser::TimeParseError, source) do
        @decimal_parser.parse(source)
      end
    end
  end

  test 'alternating old and decimal parsers in one process do not share cache results' do
    old_result = @old_parser.parse(SIGNED_SAMPLE)
    decimal_result = @decimal_parser.parse(SIGNED_SAMPLE)

    assert_equal_event_time(Fluent::EventTime.new(-1, 500_000_000), old_result)
    assert_equal_event_time(Fluent::EventTime.new(-2, 500_000_000), decimal_result)
    assert_not_same(old_result, decimal_result)

    4.times do
      assert_same(old_result, @old_parser.parse(SIGNED_SAMPLE))
      assert_same(decimal_result, @decimal_parser.parse(SIGNED_SAMPLE))
    end

    ['1700000000.123456789', '-0.000000001', SIGNED_SAMPLE].each do |source|
      assert_equal_event_time(@old_parser.parse(source), @old_parser.parse(source))
      assert_equal_event_time(@decimal_parser.parse(source), @decimal_parser.parse(source))
    end
  end

  test 'TimeMixin selects decimal parser and formatter by explicit time_type' do
    parser_dummy = DummyTimeParser.new
    parser_dummy.configure(config_element('parse', '', { 'time_type' => 'decimal' }))
    parser = parser_dummy.time_parser_create

    assert_instance_of(Fluent::NumericTimeParser, parser)
    assert_equal_event_time(Fluent::EventTime.new(-2, 500_000_000), parser.parse(SIGNED_SAMPLE))

    formatter_dummy = DummyTimeFormatter.new
    formatter_dummy.configure(config_element('format', '', { 'time_type' => 'decimal' }))
    formatter = formatter_dummy.time_formatter_create

    assert_instance_of(Fluent::NumericTimeFormatter, formatter)
    assert_equal(SIGNED_SAMPLE, formatter.format(Fluent::EventTime.new(-2, 500_000_000)))
  end

  test 'mixed parser can use decimal as a fallback convention' do
    parser = Fluent::MixedTimeParser.new(:mixed, nil, nil, nil, nil, false, ['decimal'])
    assert_equal_event_time(Fluent::EventTime.new(-2, 500_000_000), parser.parse(SIGNED_SAMPLE))

    assert_raise(Fluent::TimeParser::TimeParseError) do
      parser.parse('1.12345678901')
    end
  end

  test 'extract helper accepts decimal time_type' do
    @extract_dummy = DummyExtract.new
    @extract_dummy.configure(
      config_element(
        'ROOT', '', {},
        [config_element('extract', '', { 'time_key' => 'time', 'time_type' => 'decimal' })]
      )
    )

    time = @extract_dummy.extract_time_from_record({ 'time' => SIGNED_SAMPLE })
    assert_equal_event_time(Fluent::EventTime.new(-2, 500_000_000), time)
  end

  test 'jia and yi switch positions satisfy the signed-window ledger only as opposite choices' do
    switch_positions = [:before_pair, :after_pair]

    windows_for = lambda do |device, position|
      parser = position == :before_pair ? @decimal_parser : @old_parser
      2.times.map { parser.parse(SIGNED_SAMPLE).sec }
    end

    ledger_for = lambda do |jia_position, yi_position|
      counts = Hash.new(0)
      windows_for.call(:jia, jia_position).each { |window| counts[window] += 1 }
      windows_for.call(:yi, yi_position).each { |window| counts[window] += 1 }
      counts
    end

    expected_summary = { EARLY_WINDOW => 2, LATE_WINDOW => 2 }
    solutions = switch_positions.product(switch_positions).select do |jia_position, yi_position|
      ledger_for.call(jia_position, yi_position) == expected_summary
    end

    assert_equal(
      [[:before_pair, :after_pair], [:after_pair, :before_pair]],
      solutions
    )

    confirmed_jia_early = solutions.select do |jia_position, _yi_position|
      windows_for.call(:jia, jia_position).first == EARLY_WINDOW
    end
    assert_equal([[:before_pair, :after_pair]], confirmed_jia_early)

    _, yi_position = confirmed_jia_early.first
    assert_equal([LATE_WINDOW, LATE_WINDOW], windows_for.call(:yi, yi_position))

    both_early_claim = switch_positions.product(switch_positions).select do |jia_position, yi_position|
      windows_for.call(:jia, jia_position).first == EARLY_WINDOW &&
        windows_for.call(:yi, yi_position).first == EARLY_WINDOW &&
        ledger_for.call(jia_position, yi_position) == expected_summary
    end
    assert_empty(both_early_claim)
    assert_equal({ EARLY_WINDOW => 4 }, ledger_for.call(:before_pair, :before_pair))

    assert_equal([EARLY_WINDOW, EARLY_WINDOW], windows_for.call(:jia, :before_pair))
    assert_equal([EARLY_WINDOW, EARLY_WINDOW], windows_for.call(:yi, :before_pair))
  end
end
