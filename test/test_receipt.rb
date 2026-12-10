require_relative "helper"
require_relative "support/test_option_table_components"
require_relative "support/test_close_yielding_transform"
require_relative "support/test_yielding_transform"
require_relative "support/test_array_destination"

class TestReceipt < Kiba::Test
  def with_receipt(job)
    receipt = Kiba::Receipt.new
    job.config[:kiba] = {runner: Kiba::StreamingRunner, receipt: receipt}
    [job, receipt]
  end

  def test_run_without_receipt_keeps_working_as_before
    output = []
    Kiba.run do
      source TableEmittingSource, {rows: [{id: 1}]}
      destination TestArrayDestination, output
    end
    assert_equal [{id: 1}], output
  end

  def test_records_every_stage_with_instantiation_snapshot
    table = {rows: [{id: 1}], value: "initial"}
    job = Kiba.parse do
      source TableEmittingSource, table
      transform InstantiationCapturingTransform, table
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    assert_equal [:sources, :transforms, :destinations],
      receipt.stages.map { |stage| stage[:section] }
    source_stage = receipt.stages_for(:sources).first
    assert_equal TableEmittingSource, source_stage[:klass]
    assert_equal({rows: [{id: 1}], value: "initial"}, source_stage[:args].first)
    assert_kind_of Float, source_stage[:instantiated_at]
    assert_equal 0, source_stage[:sequence]
  end

  def test_instantiation_snapshot_cannot_be_changed_by_later_mutation
    table = {rows: [{id: 1}], value: "initial"}
    job = Kiba.parse do
      source TableEmittingSource, table
      transform InstantiationCapturingTransform, table
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)
    table[:value] = "changed-after-run"

    assert_equal "initial",
      receipt.stages_for(:transforms).first[:args].first[:value]
  end

  def test_runtime_write_only_reaches_live_readers
    options = {value: "initial"}
    job = Kiba.parse do
      source RuntimeWritingSource, options, "runtime", [{id: 1}, {id: 2}]
      transform InstantiationCapturingTransform, options
      transform LiveValueTransform, options
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    stages = receipt.stages_for(:transforms)
    # both snapshots were taken at instantiation, before the runtime write
    assert_equal "initial", stages[0][:args].first[:value]
    assert_equal "initial", stages[1][:args].first[:value]
    # the instantiation-only reader kept the registered value...
    captured_rows = stages[0][:interactions].map { |event| event[:returned] }
    assert_equal ["initial", "initial"], captured_rows.map { |row| row[:captured_at_init] }
    # ...while the live reader observed the actual runtime value
    live_rows = stages[1][:interactions].map { |event| event[:returned] }
    assert_equal ["runtime", "runtime"], live_rows.map { |row| row[:live_value] }
  end

  def test_records_source_emissions_and_destination_writes
    job = Kiba.parse do
      source TableEmittingSource, {rows: [{id: 1}, {id: 2}]}
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    emitted = receipt.stages_for(:sources).first[:interactions]
    assert_equal [:emitted, :emitted], emitted.map { |event| event[:kind] }
    assert_equal [{id: 1}, {id: 2}], emitted.map { |event| event[:row] }

    written = receipt.stages_for(:destinations).first[:interactions]
    assert_equal [:written, :written, :closing], written.map { |event| event[:kind] }
  end

  def test_recorded_input_is_safe_from_in_place_mutation
    job = Kiba.parse do
      source TableEmittingSource, {rows: [{id: 1}]}
      transform InPlaceMutatingTransform
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    event = receipt.stages_for(:transforms).first[:interactions].first
    refute event[:input].key?(:mutated)
    assert event[:returned].key?(:mutated)
  end

  def test_records_rows_yielded_while_processing
    job = Kiba.parse do
      source TableEmittingSource, {rows: [{tags: [:a, :b]}]}
      transform TestYieldingTransform
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    event = receipt.stages_for(:transforms).first[:interactions].first
    assert_equal [{item: :a}, {item: :b}], event[:yielded]
    assert_equal({item: "classic-return-value"}, event[:returned])
  end

  def test_records_close_yielding_transforms
    # a close-only transform gets no input rows, matching runner semantics
    job = Kiba.parse do
      source TableEmittingSource, {rows: []}
      transform CloseYieldingTransform, yield_on_close: [:a, :b]
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    events = receipt.stages_for(:transforms).first[:interactions]
    close_event = events.find { |event| event[:kind] == :closed }
    assert_equal [:a, :b], close_event[:yielded]
  end

  def test_interleaved_runs_keep_independent_receipts_and_values
    table = {rows: [{id: 1}], value: "base"}
    base = Kiba.parse do
      source TableEmittingSource, table
      transform LiveValueTransform, table
      destination CloseableArrayDestination
    end
    version_a = base.derive
    version_b = base.derive
    version_a, receipt_a = with_receipt(version_a)
    version_b, receipt_b = with_receipt(version_b)
    version_a.sources[0][:args].first[:value] = "shift-a"
    version_b.sources[0][:args].first[:value] = "shift-b"

    Kiba.run(version_b)
    Kiba.run(version_a)

    assert_equal "shift-b",
      receipt_b.stages_for(:transforms).first[:args].first[:value]
    assert_equal "shift-a",
      receipt_a.stages_for(:transforms).first[:args].first[:value]
    assert_equal "shift-b",
      receipt_b.stages_for(:transforms).first[:interactions].first[:returned][:live_value]
    assert_equal "shift-a",
      receipt_a.stages_for(:transforms).first[:interactions].first[:returned][:live_value]
  end

  def test_receipt_stays_inspectable_when_a_stage_fails
    job = Kiba.parse do
      source TableEmittingSource, {rows: [{id: 1}]}
      transform { |_| raise "boom" }
    end
    job, receipt = with_receipt(job)
    assert_raises(RuntimeError) { Kiba.run(job) }

    source_stage = receipt.stages_for(:sources).first
    assert_equal [{id: 1}],
      source_stage[:interactions].map { |event| event[:row] }
    assert_equal :transforms, receipt.stages.last[:section]
  end

  def test_events_are_sequenced_with_monotonic_timestamps
    job = Kiba.parse do
      source TableEmittingSource, {rows: [{id: 1}, {id: 2}]}
      transform LiveValueTransform, {value: "v"}
      destination CloseableArrayDestination
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    sequences = receipt.stages.flat_map do |stage|
      [stage[:sequence]] + stage[:interactions].map { |event| event[:sequence] }
    end
    # every event got a unique, contiguous global sequence number
    assert_equal (0...sequences.size).to_a, sequences.sort
    assert_equal sequences.size, sequences.uniq.size

    # within a stage, instantiation precedes every interaction
    receipt.stages.each do |stage|
      stage[:interactions].each do |event|
        assert stage[:instantiated_at] <= event[:at]
      end
    end
  end

  def test_runtime_write_only_reaches_the_approved_redirected_reader
    table_a = {value: "A-initial"}
    table_b = {value: "B-before-run"}
    job = Kiba.parse do
      # writes into table_b only while the run is streaming
      source RuntimeWritingSource, table_b, "B-runtime", [{id: 1}]
      # keeps whatever was registered at instantiation
      transform InstantiationCapturingTransform, table_a
      # approved handover: this (and only this) stage reads table_b live
      transform LiveValueTransform, table_a
      destination CloseableArrayDestination
    end
    Kiba::Control::ChangeSet.new(job)
      .redirect_stage(:transforms, 1, at: 0, to: table_b)
      .apply

    job, receipt = with_receipt(job)
    Kiba.run(job)

    transforms = receipt.stages_for(:transforms)
    assert_equal "A-initial",
      transforms[0][:interactions].first[:returned][:captured_at_init]
    assert_equal "B-runtime",
      transforms[1][:interactions].first[:returned][:live_value]
    # receipt keeps the instantiation-time view distinct from runtime data
    assert_equal "B-before-run", transforms[1][:args].first[:value]
  end

  def test_pre_and_post_processes_are_recorded
    job = Kiba.parse do
      pre_process { 1 + 1 }
      source TableEmittingSource, {rows: []}
      post_process { 2 + 2 }
    end
    job, receipt = with_receipt(job)
    Kiba.run(job)

    assert_equal [:pre_processes, :sources, :post_processes],
      receipt.stages.map { |stage| stage[:section] }
    assert_equal :called,
      receipt.stages_for(:pre_processes).first[:interactions].first[:kind]
    assert_equal :called,
      receipt.stages_for(:post_processes).first[:interactions].first[:kind]
  end
end
