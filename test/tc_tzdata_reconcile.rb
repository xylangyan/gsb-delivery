require File.join(File.expand_path(File.dirname(__FILE__)), 'test_utils')
require 'stringio'
require 'tmpdir'
require 'tzinfo/data/tzdatareconciler'

class TCTZDataReconcile < Minitest::Test
  FIXTURE_ROOT = File.join(File.expand_path(File.dirname(__FILE__)), 'tzdata_reconcile')
  OLD_DIR = File.join(FIXTURE_ROOT, 'old')
  NEW_DIR = File.join(FIXTURE_ROOT, 'new')

  # Source line numbers in the two reconcile fixtures (the two files are kept
  # line-for-line aligned).
  RULE_1_LINE = 5   # Jan 2 00:00u, save 1:00
  RULE_2_LINE = 6   # Dec 31 22:30u, save 0:30
  FIXED_FIRST_LINE = 8
  FIXED_MIDDLE_LINE = 9
  FIXED_LAST_LINE = 10
  RULED_FIRST_LINE = 12
  RULED_MIDDLE_LINE = 13
  RULED_LAST_LINE = 14

  WINDOW_FROM = Time.utc(2023, 12, 31, 22, 0)
  WINDOW_TO = Time.utc(2024, 1, 1, 1, 0)
  OLD_BOUNDARY = Time.utc(2023, 12, 31, 22, 30)
  NEW_BOUNDARY = Time.utc(2023, 12, 31, 23, 30)

  def setup
    @reconciler = TZInfo::Data::TZDataReconciler.new(OLD_DIR, NEW_DIR)
    @reconciler.compile
  end

  def test_uses_half_open_utc_intervals_without_per_second_records
    report = @reconciler.reconcile('Recon/Fixed', WINDOW_FROM, WINDOW_TO)

    assert_equal(WINDOW_FROM.to_i, report.from_utc)
    assert_equal(WINDOW_TO.to_i, report.to_utc)

    boundaries = report.segments.collect(&:start_utc) + [report.segments.last.end_utc]
    assert_equal([WINDOW_FROM.to_i, OLD_BOUNDARY.to_i, NEW_BOUNDARY.to_i, WINDOW_TO.to_i], boundaries)

    report.segments.each_cons(2) do |first, second|
      assert_equal(first.end_utc, second.start_utc)
    end

    # Only three segments for a three hour window straddling two boundaries.
    assert_equal(3, report.segments.length)
  end

  def test_fixed_zone_keeps_wall_clock_but_records_offset_differences
    report = @reconciler.reconcile('Recon/Fixed', WINDOW_FROM, WINDOW_TO)
    before, middle, after = report.segments

    assert(before.identical?)
    assert(after.identical?)

    assert_equal([OLD_BOUNDARY.to_i, NEW_BOUNDARY.to_i], [middle.start_utc, middle.end_utc])

    # Old revision has already handed off to 2:00 with no adjustment; the new
    # revision is still on the 1:00 standard offset plus the fixed 1:00.
    assert_equal(7200, middle.left.base_utc_offset)
    assert_equal(0, middle.left.std_offset)
    assert_equal(7200, middle.left.observed_utc_offset)
    assert_equal(3600, middle.right.base_utc_offset)
    assert_equal(3600, middle.right.std_offset)
    assert_equal(7200, middle.right.observed_utc_offset)

    assert_equal(%w[ARC ARC], [middle.left.abbreviation, middle.right.abbreviation])
    assert_equal([:base_utc_offset, :std_offset], middle.differences)
    refute_includes(middle.differences, :abbreviation)
    refute(middle.clock_changed?, 'the wall clock must stay identical across the boundary window')

    # Fixed adjustments are traced to the Zone line, with no Rule line.
    assert_nil(middle.left.rule_file)
    assert_nil(middle.right.rule_file)
    assert_equal(FIXED_LAST_LINE, middle.left.zone_line)
    assert_equal(FIXED_MIDDLE_LINE, middle.right.zone_line)
  end

  def test_fixed_zone_handoffs_record_time_reference_and_conversion_offsets
    report = @reconciler.reconcile('Recon/Fixed', WINDOW_FROM, WINDOW_TO)
    middle = report.segments[1]
    after = report.segments[2]

    assert_equal(:wall_clock, middle.left.time_reference)
    assert_equal(3600, middle.left.conversion_utc_offset)
    assert_equal(3600, middle.left.conversion_std_offset)

    assert_equal(:standard, after.right.time_reference)
    assert_equal(3600, after.right.conversion_utc_offset)
    assert_equal(3600, after.right.conversion_std_offset)

    old_zone = @reconciler.parser(:left).zones['Recon/Fixed']
    new_zone = @reconciler.parser(:right).zones['Recon/Fixed']

    old_handoff = old_zone.handoffs.find {|h| h.timestamp_value == OLD_BOUNDARY.to_i}
    new_handoff = new_zone.handoffs.find {|h| h.timestamp_value == NEW_BOUNDARY.to_i}

    assert_equal(FIXED_MIDDLE_LINE, old_handoff.source_line)
    assert_equal(:wall_clock, old_handoff.time_reference)
    assert_equal(FIXED_MIDDLE_LINE, new_handoff.source_line)
    assert_equal(:standard, new_handoff.time_reference)
  end

  def test_ruled_zone_records_the_second_rule_taking_effect_in_new_revision
    report = @reconciler.reconcile('Recon/Ruled', WINDOW_FROM, WINDOW_TO)
    middle = report.segments[1]

    # The old revision hands off at 22:30; the new revision applies the second
    # rule (save 0:30) through to the 23:30 handoff.
    assert_equal(7200, middle.left.base_utc_offset)
    assert_equal(0, middle.left.std_offset)
    assert_equal(7200, middle.left.observed_utc_offset)
    assert_nil(middle.left.rule_file)
    assert_equal(RULED_LAST_LINE, middle.left.zone_line)

    assert_equal(3600, middle.right.base_utc_offset)
    assert_equal(1800, middle.right.std_offset)
    assert_equal(5400, middle.right.observed_utc_offset)
    assert_equal(RULE_2_LINE, middle.right.rule_line)
    assert_equal(RULED_MIDDLE_LINE, middle.right.zone_line)

    assert(middle.clock_changed?, 'the ruled zone changes the wall clock in the new revision')
    assert_equal([:base_utc_offset, :std_offset], middle.differences)
  end

  def test_ruled_zone_keeps_evidence_of_the_suppressed_second_rule
    report = @reconciler.reconcile('Recon/Ruled', WINDOW_FROM, WINDOW_TO)

    assert_equal(1, report.suppressed_rules.length)
    suppressed = report.suppressed_rules.first

    assert_equal('old', suppressed.revision)
    assert_equal(RULE_2_LINE, suppressed.rule_line)
    assert_equal(RULED_MIDDLE_LINE, suppressed.zone_line)
    assert_equal(OLD_BOUNDARY.to_i, suppressed.would_have_switched_at_utc)
    assert_equal(1800, suppressed.saved_offset)

    old_zone = @reconciler.parser(:left).zones['Recon/Ruled']
    handoff = old_zone.handoffs.find {|h| h.timestamp_value == OLD_BOUNDARY.to_i}

    assert(handoff.suppressed_rules?)
    source = handoff.suppressed_rule_sources.first
    assert_equal(RULE_2_LINE, source[:line])
    assert_equal(1800, source[:save])

    # The new revision applies the rule instead, so nothing is suppressed there.
    new_zone = @reconciler.parser(:right).zones['Recon/Ruled']
    assert(new_zone.handoffs.none?(&:suppressed_rules?))

    new_handoff = new_zone.handoffs.find {|h| h.timestamp_value == NEW_BOUNDARY.to_i}
    assert_equal(:standard, new_handoff.time_reference)
    assert_equal(3600, new_handoff.utc_offset)
    assert_equal(1800, new_handoff.std_offset)
  end

  def test_boundaries_are_half_open_at_the_second
    old_fixed = @reconciler.parser(:left).zones['Recon/Fixed']
    new_fixed = @reconciler.parser(:right).zones['Recon/Fixed']

    just_before = OLD_BOUNDARY.to_i - 1
    at_boundary = OLD_BOUNDARY.to_i

    before_old = old_fixed.transition_for_utc(just_before)
    at_old = old_fixed.transition_for_utc(at_boundary)
    before_new = new_fixed.transition_for_utc(just_before)
    at_new = new_fixed.transition_for_utc(at_boundary)

    assert_equal([3600, 3600], [before_old.utc_offset, before_old.std_offset])
    assert_equal([7200, 0], [at_old.utc_offset, at_old.std_offset])

    # The new boundary is an hour later, so the old boundary changes nothing.
    assert_equal([3600, 3600], [before_new.utc_offset, before_new.std_offset])
    assert_equal([3600, 3600], [at_new.utc_offset, at_new.std_offset])

    at_new_boundary = new_fixed.transition_for_utc(NEW_BOUNDARY.to_i)
    assert_equal([7200, 0], [at_new_boundary.utc_offset, at_new_boundary.std_offset])
  end

  def test_values_outside_the_shared_window_agree
    report = @reconciler.reconcile('Recon/Fixed',
      Time.utc(2022, 1, 1), Time.utc(2025, 1, 1))

    # Only the segment between the two handoffs differs.
    assert_equal(1, report.differing_segments.length)
    differing = report.differing_segments.first
    assert_equal([OLD_BOUNDARY.to_i, NEW_BOUNDARY.to_i],
      [differing.start_utc, differing.end_utc])

    identical = report.segments - report.differing_segments
    assert(identical.all?(&:identical?))

    first = report.segments.first
    assert_equal(7200, first.left.base_utc_offset)
    assert_equal(0, first.left.std_offset)

    last = report.segments.last
    assert_equal(7200, last.left.base_utc_offset)
    assert_equal(0, last.left.std_offset)
  end

  def test_generated_modules_are_ordinary_tzinfo_data_modules
    Dir.mktmpdir do |output_dir|
      @reconciler.compile(output_dir)

      %w[left right].each do |side|
        %w[Fixed Ruled].each do |zone|
          path = File.join(output_dir, side, 'definitions', 'Recon', "#{zone}.rb")
          assert(File.file?(path))
        end
      end

      # Load the new revision's module and drive it through TZInfo itself.
      right_path = File.join(output_dir, 'right', 'definitions', 'Recon', 'Ruled.rb')
      require right_path
      info = TZInfo::Data::Definitions::Recon::Ruled.get

      assert_kind_of(TZInfo::DataSources::TransitionsDataTimezoneInfo, info)

      # Just before the old boundary the new revision observes 1:00 + 1:00.
      ts = TZInfo::Timestamp.utc(OLD_BOUNDARY.to_i - 1)
      assert_equal(3600, info.period_for(ts).base_utc_offset)
      assert_equal(3600, info.period_for(ts).std_offset)

      # At the old boundary the new revision's second rule (0:30) has just
      # taken effect because it switches at exactly 22:30.
      ts = TZInfo::Timestamp.utc(OLD_BOUNDARY.to_i)
      assert_equal(1800, info.period_for(ts).std_offset)

      # Between the boundaries the new revision keeps the 0:30 rule.
      ts = TZInfo::Timestamp.utc(NEW_BOUNDARY.to_i - 1)
      assert_equal(1800, info.period_for(ts).std_offset)
      assert_equal('ARC', info.period_for(ts).zone_identifier)

      # At the new boundary the observance handoff reaches 2:00 with no save.
      ts = TZInfo::Timestamp.utc(NEW_BOUNDARY.to_i)
      assert_equal(7200, info.period_for(ts).base_utc_offset)
      assert_equal(0, info.period_for(ts).std_offset)
    end
  end

  def test_text_report_documents_the_differences
    report = @reconciler.reconcile('Recon/Ruled', WINDOW_FROM, WINDOW_TO)
    text = report.to_text

    assert_includes(text, '[2023-12-31 22:30:00 UTC, 2023-12-31 23:30:00 UTC)')
    assert_includes(text, 'wall clock changed')
    assert_includes(text, 'reconcile:6')
    assert_includes(text, 'blocked by Zone line reconcile:13')
    assert_includes(text, 'handoff standard')
  end

  def test_command_line_entry_point_returns_a_report
    output = capture_stdout do
      @report = TZInfo::Data::TZDataReconciler.run([
        OLD_DIR, NEW_DIR, 'Recon/Fixed',
        '2023-12-31 22:00:00', '2024-01-01 01:00:00',
        '--label-left', 'old', '--label-right', 'new'])
    end

    assert_kind_of(TZInfo::Data::TZDataReconciler::Report, @report)
    assert_equal(3, @report.segments.length)
    assert_includes(output, 'Reconciliation for Recon/Fixed')
    assert_includes(output, 'wall clock unchanged')
  end

  private

    def capture_stdout
      original_stdout = $stdout
      $stdout = StringIO.new
      yield
      $stdout.string
    ensure
      $stdout = original_stdout
    end
end
