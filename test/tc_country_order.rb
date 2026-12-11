# encoding: UTF-8

require File.join(File.expand_path(File.dirname(__FILE__)), 'test_utils')
require 'tzinfo/data/country_order'
require 'tmpdir'
require 'rbconfig'
require 'json'

class TCCountryOrder < Minitest::Test
  FIXTURES = File.expand_path(File.join(File.dirname(__FILE__), 'fixtures', 'country_order'))
  LIB_DIR = File.expand_path(File.join(File.dirname(__FILE__), '..', 'lib'))

  def source
    TZInfo::Data::CountryOrder::Source.load(FIXTURES)
  end

  def signoff(name, countries, locks = [])
    TZInfo::Data::CountryOrder::Signoff.from_hash(
      'name' => name, 'countries' => countries, 'locks' => locks)
  end

  def planner
    TZInfo::Data::CountryOrder::Planner.new(source)
  end

  def test_compiled_orders_are_primary_then_shared_in_source_order
    compiled = source.compiled_orders

    assert_equal([2, 3, 12, 13, 4, 5], compiled['AA'])
    assert_equal([4, 5, 6, 7, 8, 9], compiled['BB'])
    assert_equal([8, 9, 10, 11, 12, 13], compiled['CC'])
  end

  def test_original_round_trip_preserves_every_field
    source.rows.each do |row|
      assert_equal(row.text, source.reordered_lines([row.line]).first)
    end
  end

  def test_reordering_own_rows_does_not_touch_other_countries
    plan = planner.plan([signoff('AA own swap', {'AA' => %w[Test/A2 Test/A1 Test/S5 Test/S6 Test/S1 Test/S2]})])

    assert_equal([3, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13], plan.order)
    assert_equal(%w[Test/A2 Test/A1 Test/S5 Test/S6 Test/S1 Test/S2],
      identifiers(plan, 'AA'))
    assert_empty(plan.ripple)
    assert_equal(2, plan.moves)
  end

  def test_shared_row_reorder_ripples_to_the_other_country
    plan = planner.plan([signoff('BB shared swap',
      {'BB' => %w[Test/B1 Test/B2 Test/S2 Test/S1 Test/S3 Test/S4]})])

    assert_equal(%w[Test/B1 Test/B2 Test/S2 Test/S1 Test/S3 Test/S4],
      identifiers(plan, 'BB'))
    assert_equal(%w[Test/A1 Test/A2 Test/S5 Test/S6 Test/S2 Test/S1],
      identifiers(plan, 'AA'))
    assert_equal(%w[Test/S3 Test/S4 Test/C1 Test/C2 Test/S5 Test/S6],
      identifiers(plan, 'CC'))
    assert_equal({'AA' => %w[Test/S2 Test/S1]}, plan.ripple)
    assert_equal('affected', plan.verification['AA'])
    assert_equal('unchanged', plan.verification['CC'])
  end

  def test_shared_group_before_own_group_is_impossible
    error = assert_raises(TZInfo::Data::CountryOrder::Conflict) do
      planner.plan([signoff('AA shared first',
        {'AA' => %w[Test/S1 Test/S2 Test/A1 Test/A2 Test/S5 Test/S6]})])
    end

    assert_equal('AA shared first', error.signoff)
    assert_equal('AA', error.country)
    assert_equal(4, error.line)
    assert_match(/shared row is placed before own row at line 2/, error.reason)
  end

  def test_two_signoffs_conflict_on_a_shared_row
    first = signoff('AA conflicts', {'AA' => %w[Test/A1 Test/A2 Test/S5 Test/S6 Test/S2 Test/S1]})
    second = signoff('BB shared swap', {'BB' => %w[Test/B1 Test/B2 Test/S1 Test/S2 Test/S3 Test/S4]})

    error = assert_raises(TZInfo::Data::CountryOrder::Conflict) { planner.plan([first, second]) }

    assert_equal('BB shared swap', error.signoff)
    assert_equal('BB', error.country)
    assert_includes([4, 5], error.line)
    assert_match(/AA conflicts requires line 5 before line 4/, error.reason)
  end

  def test_lock_keeps_the_exact_original_position
    plan = planner.plan([signoff('AA lock',
      {'AA' => %w[Test/A1 Test/A2 Test/S6 Test/S5 Test/S1 Test/S2]}, [2])])

    assert_equal(2, plan.order[source.original_position(2)])
    assert_equal(%w[Test/A1 Test/A2 Test/S6 Test/S5 Test/S1 Test/S2],
      identifiers(plan, 'AA'))
  end

  def test_lock_that_cannot_stay_names_the_blocking_line
    error = assert_raises(TZInfo::Data::CountryOrder::Conflict) do
      planner.plan([signoff('AA lock conflict',
        {'AA' => %w[Test/A2 Test/A1 Test/S5 Test/S6 Test/S1 Test/S2]}, [2])])
    end

    assert_equal(2, error.line)
    assert_match(/must follow line 3/, error.reason)
  end

  def test_incomplete_signed_order_names_the_missing_line
    error = assert_raises(TZInfo::Data::CountryOrder::Conflict) do
      planner.plan([signoff('AA short', {'AA' => %w[Test/A1 Test/A2 Test/S5]})])
    end

    assert_equal('AA short', error.signoff)
    assert_equal('AA', error.country)
    assert_match(/complete order expected 6 rows, got 3/, error.reason)
  end

  def test_selector_falls_back_to_individually_feasible_signoffs
    first = signoff('AA own swap', {'AA' => %w[Test/A2 Test/A1 Test/S5 Test/S6 Test/S1 Test/S2]})
    second = signoff('conflicting AA', {'AA' => %w[Test/A1 Test/A2 Test/S5 Test/S6 Test/S2 Test/S1]})

    candidates, failures = TZInfo::Data::CountryOrder::Selector.new(planner, [first, second]).run

    assert_equal(['AA own swap'], candidates.first.names)
    assert_equal(2, candidates.first.moves)
    refute_empty(failures)
  end

  def test_selector_prefers_the_candidate_with_fewest_moves
    no_moves = signoff('no moves', {'BB' => %w[Test/S1 Test/S2 Test/B1 Test/B2 Test/S3 Test/S4]})
    four_moves = signoff('four moves', {'BB' => %w[Test/B1 Test/B2 Test/S2 Test/S1 Test/S3 Test/S4]})

    candidates, = TZInfo::Data::CountryOrder::Selector.new(planner, [no_moves, four_moves]).run

    assert_equal(['no moves'], candidates.first.names)
    assert_equal(0, candidates.first.moves)
  end

  def test_apply_writes_a_reopenable_index_and_the_reordered_source
    Dir.mktmpdir do |dir|
      index = File.join(dir, 'countries.rb')
      tab = File.join(dir, 'PO.zone1970.tab')
      auditor = TZInfo::Data::CountryOrder::Auditor.new(source, index, LIB_DIR, tab)

      result = auditor.run([signoff('BB shared swap',
        {'BB' => %w[Test/B1 Test/B2 Test/S2 Test/S1 Test/S3 Test/S4]})])

      assert(result.feasible?)
      assert(result.checks.values.all? {|check| check['ok']})
      assert_equal('signed', result.checks['BB']['status'])
      assert_equal('affected', result.checks['AA']['status'])
      assert_equal('unchanged', result.checks['CC']['status'])

      reopened = reopen(index)
      assert_equal(%w[Test/B1 Test/B2 Test/S2 Test/S1 Test/S3 Test/S4], reopened['BB'])
      assert_equal(%w[Test/A1 Test/A2 Test/S5 Test/S6 Test/S2 Test/S1], reopened['AA'])
      assert_equal(%w[Test/S3 Test/S4 Test/C1 Test/C2 Test/S5 Test/S6], reopened['CC'])

      assert_equal(expected_tab(result.plan), File.read(tab))
    end
  end

  def test_apply_failure_leaves_the_old_index_openable
    Dir.mktmpdir do |dir|
      index = File.join(dir, 'countries.rb')
      TZInfo::Data::CountryOrder::Writer.write(index, source, source.compiled_orders)
      before = File.read(index)

      result = TZInfo::Data::CountryOrder::Auditor.new(source, index, LIB_DIR).run(
        [signoff('AA shared first', {'AA' => %w[Test/S1 Test/S2 Test/A1 Test/A2 Test/S5 Test/S6]})])

      refute(result.feasible?)
      assert_equal(before, File.read(index))
      assert_equal(%w[Test/A1 Test/A2 Test/S5 Test/S6 Test/S1 Test/S2], reopen(index)['AA'])
      assert_equal(1, result.failures.length)
      assert_equal('AA', result.failures.first.country)
      assert_equal(4, result.failures.first.line)
    end
  end

  def test_source_can_be_rebuilt_from_an_index
    Dir.mktmpdir do |dir|
      path = File.join(dir, 'countries.rb')
      TZInfo::Data::CountryOrder::Writer.write(path, source, source.compiled_orders)
      rebuilt = TZInfo::Data::CountryOrder::Source.from_index(snapshot(path))

      expected = {}
      source.compiled_orders.each do |code, lines|
        expected[code] = lines.map {|line| source.row_by_line(line).record_key}
      end
      actual = {}
      rebuilt.compiled_orders.each do |code, lines|
        actual[code] = lines.map {|line| rebuilt.row_by_line(line).record_key}
      end
      assert_equal(expected, actual)
      assert_equal(source.names, rebuilt.names)
    end
  end

  def test_written_index_matches_compiled_orders
    Dir.mktmpdir do |dir|
      path = File.join(dir, 'countries.rb')
      TZInfo::Data::CountryOrder::Writer.write(path, source, source.compiled_orders)
      output, status = run_ruby(dir, <<~RUBY)
        require 'json'
        require 'tzinfo'
        module TZInfo
          module Data
            module Indexes
              module Countries
                include CountryIndexDefinition
              end
            end
          end
        end
        load ARGV[0]
        orders = {}
        TZInfo::Data::Indexes::Countries.countries.each do |code, info|
          orders[code] = info.zones.map {|zone| [zone.identifier, zone.latitude.numerator, zone.latitude.denominator, zone.longitude.numerator, zone.longitude.denominator, zone.description]}
        end
        puts JSON.generate(orders)
      RUBY
      assert(status.success?, output)

      reopened = JSON.parse(output)
      source.compiled_orders.each do |code, lines|
        expected = lines.map do |line|
          row = source.row_by_line(line)
          [row.identifier, row.latitude.numerator, row.latitude.denominator,
           row.longitude.numerator, row.longitude.denominator, row.description]
        end
        assert_equal(expected, reopened[code], code)
      end
    end
  end

  private

  def identifiers(plan, code)
    plan.compiled[code].map {|line| source.row_by_line(line).identifier}
  end

  def expected_tab(plan)
    source.reordered_lines(plan.order).map {|line| "#{line}\n"}.join
  end

  def reopen(path)
    raw = TZInfo::Data::CountryOrder::Reopener.orders(path, LIB_DIR)
    result = {}
    raw.each {|code, info| result[code] = info['zones'].map {|zone| zone[0]}}
    result
  end

  def snapshot(path)
    raw = TZInfo::Data::CountryOrder::Reopener.orders(path, LIB_DIR)
    countries = {}
    raw.each do |code, info|
      zones = info['zones'].map do |identifier, lat_num, lat_den, lon_num, lon_den, description|
        Zone.new(identifier, Rational(lat_num, lat_den), Rational(lon_num, lon_den), description)
      end
      countries[code] = Country.new(info['name'], zones)
    end
    IndexModule.new(countries)
  end

  def run_ruby(dir, script)
    cmd = [RbConfig.ruby, '-I', LIB_DIR, '-e', script, File.join(dir, 'countries.rb')]
    output = IO.popen(cmd, :err => [:child, :out]) {|io| io.read}
    [output, $?]
  end

  Country = Struct.new(:name, :zones)
  Zone = Struct.new(:identifier, :latitude, :longitude, :description)
  IndexModule = Struct.new(:countries)
end
