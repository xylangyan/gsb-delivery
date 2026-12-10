require_relative "helper"
require_relative "support/test_option_table_components"
require_relative "support/test_keyword_arguments_component"
require_relative "support/test_array_destination"

class TestControlDerivation < Kiba::Test
  def build_base_job
    table = {rows: [{id: 1}], value: "initial"}
    job = Kiba.parse do
      source TableEmittingSource, table
      transform InstantiationCapturingTransform, table
      transform LiveValueTransform, table
      destination CloseableArrayDestination
    end
    [job, table]
  end

  def test_derive_builds_an_independent_control
    job, = build_base_job
    derived = job.derive
    refute_same job, derived
    assert_instance_of Kiba::Control, derived
  end

  def test_sharing_within_one_section_is_preserved
    derived = build_base_job.first.derive
    first = derived.transforms[0][:args].first
    second = derived.transforms[1][:args].first
    assert_same first, second
  end

  def test_sharing_across_sections_is_preserved
    derived = build_base_job.first.derive
    source_table = derived.sources[0][:args].first
    transform_table = derived.transforms[0][:args].first
    assert_same source_table, transform_table
  end

  def test_nested_and_array_sharing_is_preserved
    nested = {leaf: 1}
    job = Kiba.parse do
      source TableEmittingSource, {rows: [], nested: nested, list: [nested]}
      transform InstantiationCapturingTransform, {value: nested}
    end
    derived = job.derive
    source_options = derived.sources[0][:args].first
    transform_options = derived.transforms[0][:args].first
    assert_same source_options[:nested], source_options[:list].first
    assert_same source_options[:nested], transform_options[:value]
  end

  def test_derived_copies_are_detached_from_each_other_and_from_original
    job, = build_base_job
    version_a = job.derive
    version_b = job.derive
    refute_same version_a.sources[0][:args].first, version_b.sources[0][:args].first
    refute_same job.sources[0][:args].first, version_a.sources[0][:args].first
  end

  def test_mutations_in_one_version_do_not_leak
    job, = build_base_job
    version_a = job.derive
    version_b = job.derive
    version_a.sources[0][:args].first[:added_column] = "A"

    refute version_b.sources[0][:args].first.key?(:added_column)
    refute job.sources[0][:args].first.key?(:added_column)
  end

  def test_classes_and_blocks_are_preserved_by_reference
    block = ->(row) { row }
    job = Kiba.parse do
      source TableEmittingSource, {rows: []}
      transform(&block)
    end
    derived = job.derive
    assert_equal TableEmittingSource, derived.sources[0][:klass]
    assert_same block, derived.transforms[0][:block]
  end

  def test_config_is_isolated
    job = Kiba.parse do
      extend Kiba::DSLExtensions::Config
      config :kiba, runner: Kiba::StreamingRunner
    end
    derived = job.derive
    derived.config[:kiba][:runner] = String
    assert_equal Kiba::StreamingRunner, job.config[:kiba][:runner]
  end

  def test_receipt_service_is_preserved_by_reference
    receipt = Kiba::Receipt.new
    job = Kiba.parse do
      extend Kiba::DSLExtensions::Config
      config :kiba, runner: Kiba::StreamingRunner, receipt: receipt
    end
    derived = job.derive
    assert_same receipt, derived.config[:kiba][:receipt]
  end

  def test_keyword_arguments_keep_their_flag_through_derivation
    captured = nil
    job = Kiba.parse do
      source TestKeywordArgumentsComponent,
        mandatory: "m",
        optional: "o",
        on_init: ->(values) { captured = values }
    end
    derived = job.derive
    keyword_hash = derived.sources[0][:args].last
    assert Hash.ruby2_keywords_hash?(keyword_hash)

    # the runner instantiates with klass.new(*args), proving the derived
    # job still passes the hash as keyword arguments
    Kiba.run(derived)
    assert_equal({mandatory: "m", optional: "o"}, captured)
  end

  def test_plain_positional_hash_is_not_flagged_as_keywords
    job = Kiba.parse do
      source TableEmittingSource, {rows: [], value: "x"}
    end
    derived = job.derive
    refute Hash.ruby2_keywords_hash?(derived.sources[0][:args].last)
  end

  def test_derived_job_runs_independently
    job, = build_base_job
    version_a = job.derive
    version_b = job.derive
    version_a.sources[0][:args].first[:rows] = [{id: 1}, {id: 2}]
    version_b.sources[0][:args].first[:rows] = [{id: 9}]

    out_a = []
    out_b = []
    version_a.destinations[0] = {klass: TestArrayDestination, args: [out_a], block: nil}
    version_b.destinations[0] = {klass: TestArrayDestination, args: [out_b], block: nil}

    Kiba.run(version_a)
    Kiba.run(version_b)

    assert_equal [
      {id: 1, captured_at_init: "initial", live_value: "initial"},
      {id: 2, captured_at_init: "initial", live_value: "initial"}
    ], out_a
    assert_equal [
      {id: 9, captured_at_init: "initial", live_value: "initial"}
    ], out_b
  end
end
