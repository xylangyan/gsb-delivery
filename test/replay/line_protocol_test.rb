# frozen_string_literal: true

require 'minitest/autorun'
require 'influxdb2/replay'

class LineProtocolTest < Minitest::Test
  def test_parses_integer_float_string_and_boolean_fields
    line = 'm,host=a,region=us\ west level=5i,ratio=2.5,note="hi \"x\"",on=true 1500'
    record = InfluxDB2::Replay::LineProtocol.parse(line)

    assert_equal 'm', record[:measurement]
    assert_equal({ 'host' => 'a', 'region' => 'us west' }, record[:tags])
    assert_equal :integer, record[:fields]['level'][:type]
    assert_equal 5, record[:fields]['level'][:value]
    assert_equal :float, record[:fields]['ratio'][:type]
    assert_in_delta 2.5, record[:fields]['ratio'][:value]
    assert_equal :string, record[:fields]['note'][:type]
    assert_equal 'hi "x"', record[:fields]['note'][:value]
    assert_equal :boolean, record[:fields]['on'][:type]
    assert_equal true, record[:fields]['on'][:value]
    assert_equal 1500, record[:timestamp]
  end

  def test_commas_inside_quoted_values_do_not_split_fields
    record = InfluxDB2::Replay::LineProtocol.parse('m note="a,b",v=1i 1')
    assert_equal 'a,b', record[:fields]['note'][:value]
    assert_equal 1, record[:fields]['v'][:value]
  end

  def test_rejects_lines_without_timestamp
    error = assert_raises(InfluxDB2::Replay::LineProtocol::ParseError) do
      InfluxDB2::Replay::LineProtocol.parse('m v=1i')
    end
    assert_match(/timestamp/, error.message)
  end

  def test_rejects_unknown_field_syntax
    assert_raises(InfluxDB2::Replay::LineProtocol::ParseError) do
      InfluxDB2::Replay::LineProtocol.parse('m v=nonsense 1')
    end
  end
end
