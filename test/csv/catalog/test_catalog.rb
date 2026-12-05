# frozen_string_literal: true

require "test/unit"

require "csv"

class TestCSVCatalog < Test::Unit::TestCase
  def build(source, steps, **options)
    pipeline = CSV::Catalog::Pipeline.new(steps)
    CSV::Catalog.new(source, pipeline: pipeline, **options)
  end

  def pipeline_for_sample
    [
      {
        condition: {index: 0, quoted: false, line: [2, 0]},
        output: :integer,
      },
      {
        condition: {index: 0, value_class: String},
        output: "R007",
      },
    ]
  end

  def sample_source
    <<~CSV
      id,note
      007,"line one
      continues"
      "007",single
    CSV
  end

  def converted(catalog, number, lineno, index = nil)
    result = catalog.table(number).inspect_line(lineno, index)
    result.map {|field| field.value }
  end

  def test_sample_initial_and_after_insert
    catalog = build(sample_source, pipeline_for_sample)
    assert_equal(["id", "note"], catalog.version(1).header.fields)
    assert_equal([7, "line one\ncontinues"], converted(catalog, 1, 2))
    assert_equal(["R007", "single"], converted(catalog, 1, 3))
    assert_equal([2, 3], [catalog.version(1).first_lineno, catalog.version(1).last_lineno])

    catalog.insert(2, [["new", "plain"]])
    assert_equal(["R007", "plain"], converted(catalog, 2, 2))
    assert_equal(["R007", "line one\ncontinues"], converted(catalog, 2, 3))
    assert_equal(["R007", "single"], converted(catalog, 2, 4))

    old = converted(catalog, 1, 2)
    assert_equal(7, old[0])
  end

  def test_step_actually_receives_field
    catalog = build(sample_source, pipeline_for_sample)
    line2 = catalog.table(1).inspect_line(2, 0).first
    assert_equal("007", line2.original)
    assert_equal(1, line2.steps.size)
    assert_equal(0, line2.steps.first[:step])
    assert_true(line2.steps.first[:matched])
    assert_equal(7, line2.steps.first[:produced])

    line3 = catalog.table(1).inspect_line(3, 0).first
    assert_equal(["007", "R007"], [line3.original, line3.value])
    assert_equal([false, true].map {|matched| matched },
                 [line3.steps[0][:matched], line3.steps[1][:matched]])
  end

  def test_second_step_not_reached_after_integer
    catalog = build(
      sample_source,
      [
        {condition: {index: 0, quoted: false, line: [2, 0]}, output: :integer},
        {condition: {index: 0, line: [3, 0]}, output: "R007"},
      ]
    )
    line2 = catalog.table(1).inspect_line(2, 0).first
    assert_equal(1, line2.steps.size, "integer result must short-circuit step 2")
    line3 = catalog.table(1).inspect_line(3, 0).first
    assert_equal(2, line3.steps.size, "string result must reach step 2")
    assert_true(line3.steps[1][:matched])
    assert_equal("R007", line3.steps[1][:produced])
  end

  def test_empty_and_quoted_empty_fields
    source = <<~CSV
      a,b,c,d
      "",x,,y
    CSV
    catalog = build(source, [])
    record = catalog.version(1).record_at(2)
    assert_equal(["", "x", nil, "y"], record.fields)
    assert_equal([true, false, false, false], record.quoted)

    result = catalog.table(1).inspect_line(2)
    assert_equal(4, result.size)
    assert_equal([true, false, false, false],
                 result.map {|field| field.quoted })
  end

  def test_nil_field_enters_pipeline_unless_accept_nil
    source = "a,b\nx,\n"
    catalog = build(source, [{condition: {index: 1}, output: "NIL"}])
    result = catalog.table(1).inspect_line(2, 1).first
    assert_nil(result.original)
    assert_equal("NIL", result.value)
    assert_equal(0, result.steps.first[:step])
  end

  def test_template_rle_and_big_query
    source = "id,note\n" + ("007,x\n" * 5)
    catalog = build(source, pipeline_for_sample)
    templates = catalog.version(1).templates
    assert_equal(1, templates.size)
    assert_equal(5, templates.first.count)
    assert_equal([2, 6],
                 [templates.first.first_lineno, templates.first.last_lineno])

    big = CSV::Catalog::Repository.new(catalog).version(
      [CSV::Catalog::Template.new(
        CSV::Catalog::Record.new(["007", "x"], [false, false]),
        2,
        100_000_000
      )],
      header: catalog.version(1).header,
      number: 2,
      data_start_lineno: 2
    )
    catalog.instance_variable_get(:@versions)[2] = big
    table = catalog.table(2)
    started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    counts = table.count(by_value: true, start_lineno: 2, stop_lineno: 100_000_002)
    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
    assert_operator(elapsed, :<, 1.0)
    assert_equal(50_000_000, counts[7])
    assert_equal(50_000_000, counts["R007"])
  end

  def test_window_results_in_order
    source = "id,note\n" + ("007,x\n" * 10)
    catalog = build(source, pipeline_for_sample)
    groups = catalog.table(1).group(index: 0, start_lineno: 3, stop_lineno: 9,
                                    by_value: true)
    assert_equal(["R007", 7], groups.map(&:value))
    assert_equal(6, groups.sum(&:count))

    found = catalog.table(1).find_all(index: 0, start_lineno: 3, stop_lineno: 9)
    assert_equal((3..8).to_a, found.map(&:line))
  end

  def test_delete_and_retract_renumber
    source = "id,note\n007,a\n007,b\n007,c\n"
    catalog = build(source, [{condition: {index: 0}, output: "R007"}])
    catalog.delete(3)
    assert_equal([2, 3], [catalog.latest.first_lineno, catalog.latest.last_lineno])
    assert_equal(["R007", "a"], converted(catalog, catalog.versions.last, 2))

    catalog.retract(2, 3)
    assert_equal(1, catalog.latest.size)
    assert_equal(2, catalog.latest.first_lineno)
  end

  def test_header_keeps_line_after_edits
    catalog = build(sample_source, pipeline_for_sample)
    catalog.insert(2, [["x", "y"], ["z", "w"]])
    assert_equal(1, catalog.latest.header.lineno)
    assert_equal(["id", "note"], catalog.latest.header.fields)
    assert_equal(2, catalog.latest.first_lineno)
  end

  def test_insert_rejects_partial_width
    catalog = build(sample_source, pipeline_for_sample)
    assert_raise(ArgumentError) do
      catalog.insert(2, [["only-one"]])
    end
  end

  def test_non_dividing_periods_share_one_template
    source = "n\n" + ("x\n" * 7)
    pipeline = CSV::Catalog::Pipeline.new([
      {condition: {index: 0, line: [2, 1]}, output: "A"},
    ])
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    big = CSV::Catalog::Repository.new(catalog).version(
      [CSV::Catalog::Template.new(
        CSV::Catalog::Record.new(["x"], [false]), 2, 1_000_000
      )],
      header: catalog.version(1).header,
      number: 2,
      data_start_lineno: 2
    )
    catalog.instance_variable_get(:@versions)[2] = big
    table = catalog.table(2)
    assert_equal(500_000, table.count(index: 0, by_value: true)["A"])
    assert_equal(500_000, table.count(index: 0, by_value: true)["x"])
  end

  def test_half_open_window
    source = "n\n" + ("x\n" * 7)
    pipeline = CSV::Catalog::Pipeline.new([
      {condition: {index: 0, line: [2, 1]}, output: "A"},
    ])
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    table = catalog.table(1)
    groups = table.group(index: 0, start_lineno: 2, stop_lineno: 9,
                         by_value: true)
    assert_equal({"A" => 3, "x" => 4}, groups.to_h {|g| [g.value, g.count] })
    assert_equal([2, 3, 4, 5], table.find_all(index: 0, start_lineno: 2,
                                              stop_lineno: 9,
                                              limit: 4).map(&:line))
  end

  def test_header_keeps_own_line_and_does_not_move
    catalog = build(sample_source, pipeline_for_sample)
    catalog.insert(2, [["x", "y"]])
    catalog.delete(3)
    assert_equal(1, catalog.latest.header.lineno)
    assert_equal(["id", "note"], catalog.latest.header.fields)
    assert_equal(2, catalog.latest.first_lineno)
  end

  def test_delete_does_not_walk_huge_template
    catalog = build("n\n" + ("x\n" * 3), [])
    big = CSV::Catalog::Repository.new(catalog).version(
      [CSV::Catalog::Template.new(
        CSV::Catalog::Record.new(["x"], [false]), 2, 100_000_000
      )],
      header: catalog.version(1).header,
      number: 2,
      data_start_lineno: 2
    )
    catalog.instance_variable_get(:@versions)[2] = big
    started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    catalog.delete(2, from: 2)
    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
    assert_operator(elapsed, :<, 1.0)
    assert_equal(99_999_999, catalog.latest.size)
    assert_equal(2, catalog.latest.first_lineno)
  end

  def test_accept_nil_skips_steps
    source = "a,b\nx,\n"
    pipeline = CSV::Catalog::Pipeline.new(
      [{condition: {index: 1}, output: "NIL"}],
      accept_nil: true
    )
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    result = catalog.table(1).inspect_line(2, 1).first
    assert_nil(result.value)
    assert_equal(1, result.steps.size)
    assert_true(result.steps.first[:skipped])
  end

  def test_original_output_uses_source_value
    source = "a\n007\n"
    pipeline = CSV::Catalog::Pipeline.new([
      {condition: {index: 0}, output: "R007"},
      {
        condition: {index: 0, value_class: String},
        output: :original,
      },
    ])
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    result = catalog.table(1).inspect_line(2, 0).first
    assert_equal("007", result.original)
    assert_equal("007", result.value)
    assert_equal(2, result.steps.size)
    assert_equal("007", result.steps[1][:produced])
  end

  def test_nil_output_halts_later_steps
    source = "a\nx\n"
    pipeline = CSV::Catalog::Pipeline.new([
      {condition: {index: 0}, output: nil},
      {condition: {index: 0}, output: "X"},
    ])
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    result = catalog.table(1).inspect_line(2, 0).first
    assert_nil(result.value)
    assert_equal(1, result.steps.size)
  end

  def test_non_dividing_periods_match_brute_force
    source = "n\n" + ("x\n" * 71)
    pipeline = CSV::Catalog::Pipeline.new([
      {condition: {index: 0, line: [4, 1]}, output: "A"},
      {condition: {index: 0, line: [6, 2]}, output: "B"},
    ])
    catalog = CSV::Catalog.new(source, pipeline: pipeline)
    table = catalog.table(1)
    symbolic = table.find_all(index: 0, start_lineno: 2, stop_lineno: 73)
    brute = (2...73).map do |lineno|
      record = catalog.version(1).record_at(lineno)
      info = table.info_for(record, 0)
      value = pipeline.call(record.fields[0], info, record.fields[0])
      [lineno, value]
    end
    assert_equal(brute, symbolic.map {|result| [result.line, result.value] })
  end

  def test_symbolic_matches_brute_force_across_templates
    random = Random.new(20261206)
    40.times do
      lines = Array.new(random.rand(5..80)) do
        case random.rand(4)
        when 0 then "007,x\n"
        when 1 then "\"007\",y\n"
        when 2 then "abc,z\n"
        else "\"a\nb\",w\n"
        end
      end
      source = "a,b\n" + lines.join
      modulus_a = random.rand(1..12)
      remainder_a = random.rand(0...modulus_a)
      modulus_b = random.rand(1..12)
      remainder_b = random.rand(0...modulus_b)
      steps = [
        {
          condition: {
            index: 0,
            quoted: false,
            line: [modulus_a, remainder_a],
          },
          output: :integer,
        },
        {
          condition: {
            index: 0,
            line: [modulus_b, remainder_b],
            value_class: String,
            original_class: String,
          },
          output: "M",
        },
      ]
      pipeline = CSV::Catalog::Pipeline.new(steps)
      catalog = CSV::Catalog.new(source, pipeline: pipeline)
      table = catalog.table(1)
      last = catalog.version(1).last_lineno
      next if last.nil?
      symbolic = table.find_all(index: 0, start_lineno: 2,
                                      stop_lineno: last + 1)
      brute = (2..last).map do |lineno|
        record = catalog.version(1).record_at(lineno)
        info = CSV::FieldInfo.new(0, lineno, "a", record.quoted?(0))
        [lineno, pipeline.call(record.fields[0], info, record.fields[0])]
      end
      assert_equal(brute, symbolic.map {|result| [result.line, result.value] })
    end
  end

  def test_snapshot_round_trip
    catalog = build(sample_source, pipeline_for_sample)
    catalog.insert(2, [["unit", "t"]])

    reopened = CSV::Catalog.from_snapshot(catalog.snapshot)
    assert_equal([1, 2], reopened.versions)
    assert_equal(7, reopened.table(1).inspect_line(2, 0).first.value)
    assert_equal("R007", reopened.table(2).inspect_line(2, 0).first.value)
    assert_equal("R007", reopened.table(2).inspect_line(3, 0).first.value)
  end
end




