require_relative "helper"
require_relative "support/test_option_table_components"
require_relative "support/test_keyword_arguments_component"
require_relative "support/test_mixed_arguments_component"

class TestControlChangeSet < Kiba::Test
  def build_job
    original_table = {value: "original", rows: [{id: 1}]}
    other_table = {value: "other", rows: []}
    job = Kiba.parse do
      source TableEmittingSource, original_table
      transform InstantiationCapturingTransform, original_table
      transform LiveValueTransform, other_table
      destination CloseableArrayDestination
    end
    [job, original_table, other_table]
  end

  def test_redirects_only_the_targeted_stage_argument
    job, original_table, other_table = build_job
    Kiba::Control::ChangeSet.new(job)
      .redirect_stage(:transforms, 0, at: 0, to: other_table)
      .apply

    assert_same other_table, job.transforms[0][:args].first
    assert_same original_table, job.sources[0][:args].first
    # the second transform was always registered against other_table and
    # is left untouched by the single-stage handover
    assert_same other_table, job.transforms[1][:args].first
  end

  def test_redirect_is_recorded_with_from_and_to
    job, original_table, other_table = build_job
    change_set = Kiba::Control::ChangeSet.new(job)
    change_set.redirect_stage(:transforms, 0, at: 0, to: other_table).apply

    assert_equal [{
      section: :transforms,
      stage_index: 0,
      at: 0,
      from: original_table,
      to: other_table
    }], change_set.redirects
  end

  def test_redirect_keeps_keyword_argument_semantics
    table_a = {value: "A"}
    table_b = {value: "B"}
    captured = nil
    job = Kiba.parse do
      source TestKeywordArgumentsComponent,
        mandatory: "m",
        optional: table_a,
        on_init: ->(values) { captured = values }
      # table_b is registered in the same job before the handover
      transform LiveValueTransform, table_b
    end

    Kiba::Control::ChangeSet.new(job)
      .redirect_stage(:sources, 0, at: :optional, to: table_b)
      .apply

    keyword_hash = job.sources[0][:args].last
    assert Hash.ruby2_keywords_hash?(keyword_hash)
    Kiba.run(job)
    assert_equal({mandatory: "m", optional: table_b}, captured)
  end

  def test_redirect_keeps_positional_slot_for_mixed_arguments
    table = {value: "x"}
    captured = nil
    job = Kiba.parse do
      source TestMixedArgumentsComponent, "first", mandatory: "m",
        on_init: ->(values) { captured = values }
      # the replacement table is registered in the same job
      transform LiveValueTransform, table
    end

    Kiba::Control::ChangeSet.new(job)
      .redirect_stage(:sources, 0, at: 0, to: table)
      .apply

    assert_same table, job.sources[0][:args].first
    Kiba.run(job)
    assert_same table, captured[:some_value]
  end

  def test_add_columns_reaches_every_stage_sharing_the_table
    job, original_table, _other_table = build_job
    Kiba::Control::ChangeSet.new(job)
      .add_columns(original_table, business_column: "bc")
      .apply

    assert_equal "bc", job.sources[0][:args].first[:business_column]
    assert_equal "bc", job.transforms[0][:args].first[:business_column]
    refute job.transforms[1][:args].first.key?(:business_column)
  end

  def test_original_and_new_tables_get_distinct_columns
    job, original_table, other_table = build_job
    Kiba::Control::ChangeSet.new(job)
      .add_columns(original_table, old_column: "old")
      .add_columns(other_table, new_column: "new")
      .apply

    assert_equal "old", original_table[:old_column]
    refute original_table.key?(:new_column)
    assert_equal "new", other_table[:new_column]
    refute other_table.key?(:old_column)
  end

  def test_foreign_table_redirect_is_rejected_without_mutation
    job, _original_table, _other_table = build_job
    foreign_table = {value: "foreign"}
    change_set = Kiba::Control::ChangeSet.new(job)
      .redirect_stage(:transforms, 0, at: 0, to: foreign_table)

    assert_raises(Kiba::Control::ChangeSet::InvalidChange) { change_set.apply }
    refute_same foreign_table, job.transforms[0][:args].first
    assert_empty change_set.redirects
  end

  def test_unknown_stage_or_slot_is_rejected
    job, original_table, _other_table = build_job
    assert_raises(Kiba::Control::ChangeSet::InvalidChange) do
      Kiba::Control::ChangeSet.new(job)
        .redirect_stage(:transforms, 99, at: 0, to: original_table)
        .apply
    end
    assert_raises(Kiba::Control::ChangeSet::InvalidChange) do
      Kiba::Control::ChangeSet.new(job)
        .redirect_stage(:transforms, 0, at: 5, to: original_table)
        .apply
    end
    assert_raises(Kiba::Control::ChangeSet::InvalidChange) do
      Kiba::Control::ChangeSet.new(job)
        .redirect_stage(:transforms, 0, at: :missing, to: original_table)
        .apply
    end
  end

  def test_failed_validation_rolls_back_earlier_orders_in_the_same_set
    job, original_table, _other_table = build_job
    change_set = Kiba::Control::ChangeSet.new(job)
    change_set
      .add_columns(original_table, would_be_column: "x")
      .redirect_stage(:transforms, 99, at: 0, to: original_table)

    assert_raises(Kiba::Control::ChangeSet::InvalidChange) { change_set.apply }
    refute original_table.key?(:would_be_column)
  end

  def test_perform_failure_also_rolls_back
    frozen_table = {value: "frozen"}.freeze
    job = Kiba.parse do
      source TableEmittingSource, frozen_table
      transform LiveValueTransform, frozen_table
    end
    change_set = Kiba::Control::ChangeSet.new(job)
      .add_columns(frozen_table, extra: "no")

    assert_raises(Kiba::Control::ChangeSet::InvalidChange) { change_set.apply }
    refute frozen_table.key?(:extra)
    assert_same frozen_table, job.transforms[0][:args].first
  end

  def test_columns_can_only_be_added_to_registered_hash_tables
    job, _original_table, _other_table = build_job
    assert_raises(Kiba::Control::ChangeSet::InvalidChange) do
      Kiba::Control::ChangeSet.new(job)
        .add_columns({value: "unregistered"}, x: 1)
        .apply
    end
    assert_raises(Kiba::Control::ChangeSet::InvalidChange) do
      Kiba::Control::ChangeSet.new(job)
        .add_columns(42, x: 1)
        .apply
    end
  end

  def test_changes_on_a_derived_job_leave_the_original_untouched
    base_job, original_table, other_table = build_job
    derived = base_job.derive
    Kiba::Control::ChangeSet.new(derived)
      .redirect_stage(:transforms, 0, at: 0, to: derived.transforms[1][:args].first)
      .add_columns(derived.sources[0][:args].first, derived_column: "d")
      .apply

    assert_same original_table, base_job.transforms[0][:args].first
    refute base_job.sources[0][:args].first.key?(:derived_column)
    assert_equal "d", derived.sources[0][:args].first[:derived_column]
    assert_equal "other", other_table[:value]
  end
end
