# frozen_string_literal: true
require_relative "helper"

class TestRakeIntake < Rake::TestCase
  def setup
    super

    @manifest = Rake::Intake::Manifest.new
    @intake = Rake::Intake::Coordinator.new(Rake.application,
                                            manifest: @manifest)

    # One rule table shared by every station, tried in declaration order.
    rule ".ready" => [".norm", ".qa"] do |t|
      File.write(t.name, t.sources.join(","))
    end
    rule ".ready" => [".alt"] do |t|
      File.write(t.name, t.sources.join(","))
    end
    rule ".norm" => [".raw"] do |t|
      File.write(t.name, t.sources.join(","))
    end
    rule ".norm" => [".backup"] do |t|
      File.write(t.name, t.sources.join(","))
    end
    rule ".audit" => [".norm"] do |t|
      File.write(t.name, t.sources.join(","))
    end

    File.write("s1.raw", "raw v1")
    File.write("s1.backup", "backup v1")
    File.write("s1.alt", "alt v1")
    @v_raw = @intake.receive("s1.raw")
    @v_backup = @intake.receive("s1.backup")
    @v_alt = @intake.receive("s1.alt")

    @intake.deliver("s1.ready") # .qa missing, falls back to s1.alt
    @intake.deliver("s1.audit") # builds s1.norm from s1.raw

    # The qa voucher arrives late, timestamped earlier than every
    # generated file of the station.
    File.write("s1.qa", "qa v1")
    past = Time.now - 3600
    File.utime(past, past, "s1.qa")
    @v_qa = @intake.fingerprint("s1.qa")
  end

  def correction_slip(additions: {}, retractions: {})
    Rake::Intake::CorrectionSlip.new(
      station: "s1", targets: ["s1.ready"],
      additions: additions, retractions: retractions)
  end

  def test_initial_shift_log_records_actual_sources
    ready = @manifest.entry("s1.ready")
    assert ready.generated?
    assert_equal({ "s1.alt" => @v_alt }, ready.sources)

    norm = @manifest.entry("s1.norm")
    assert_equal({ "s1.raw" => @v_raw }, norm.sources)

    audit = @manifest.entry("s1.audit")
    assert_equal ["s1.norm"], audit.sources.keys
    assert_equal @manifest.version("s1.norm"), audit.sources["s1.norm"]
  end

  def test_precheck_addition_only_replans_ready_and_keeps_valid_products
    slip = correction_slip(additions: { "s1.qa" => @v_qa })

    report = @intake.precheck(slip)

    ready = report["s1.ready"]
    assert_equal :reissue, ready.decision
    assert_equal ["s1.norm", "s1.qa"], ready.sources
    assert_equal ["s1.alt"], ready.previous_sources

    refute report.reissue?("s1.norm"),
           "still valid .norm must not be reissued"
    refute report.reissue?("s1.audit"),
           "still valid .audit must not be reissued"
  end

  def test_precheck_does_not_execute_record_or_leave_tasks_behind
    slip = correction_slip(additions: { "s1.qa" => @v_qa })
    ready_version = @manifest.version("s1.ready")
    norm_version = @manifest.version("s1.norm")

    @intake.precheck(slip)

    assert_equal "s1.alt", File.read("s1.ready"),
                 "precheck must not run rule actions"
    assert_equal ready_version, @manifest.version("s1.ready")
    assert_equal norm_version, @manifest.version("s1.norm")
    assert_nil @manifest.entry("s1.qa"),
               "precheck must not register the slip's additions"
    assert_equal ["s1.alt"], Rake::Task["s1.ready"].sources
    assert_nil Rake.application.lookup("s1.qa"),
               "precheck must not leave tried tasks behind"
  end

  def test_reverted_dry_run_still_selects_alt
    @intake.precheck(correction_slip(additions: { "s1.qa" => @v_qa }))

    report = @intake.precheck(correction_slip)

    ready = report["s1.ready"]
    assert_equal :keep, ready.decision
    assert_equal ["s1.alt"], ready.sources
  end

  def test_precheck_with_retraction_rebuilds_norm_from_backup
    slip = correction_slip(additions: { "s1.qa" => @v_qa },
                           retractions: { "s1.raw" => @v_raw })

    report = @intake.precheck(slip)

    order = report.reissues.map(&:target)
    assert_equal "s1.norm", order.first,
                 ".norm must be rebuilt before its dependents"
    assert_equal %w[s1.audit s1.norm s1.ready], order.sort

    norm = report["s1.norm"]
    assert_equal ["s1.backup"], norm.sources
    assert_includes norm.reasons,
                    { code: :source_retracted, path: "s1.raw",
                      version: @v_raw }

    audit = report["s1.audit"]
    assert_equal ["s1.norm"], audit.sources
    assert audit.reasons.any? { |reason|
      reason[:code] == :source_retracted &&
        reason[:path] == "s1.raw" && reason[:version] == @v_raw
    }, "reasons must point at the retracted source version: " \
       "#{audit.reasons.inspect}"

    ready = report["s1.ready"]
    assert_equal ["s1.norm", "s1.qa"], ready.sources

    # The old generated files are still on disk, newer than the late
    # voucher; they must not be taken for approved incoming files.
    assert File.exist?("s1.norm")
    assert File.mtime("s1.norm") > File.mtime("s1.qa")
  end

  def test_commit_applies_slip_and_reissues_affected_products
    slip = correction_slip(additions: { "s1.qa" => @v_qa },
                           retractions: { "s1.raw" => @v_raw })

    @intake.commit(slip)

    assert_equal "s1.backup", File.read("s1.norm")
    assert_equal "s1.norm", File.read("s1.audit")
    assert_equal "s1.norm,s1.qa", File.read("s1.ready")

    assert_nil @manifest.entry("s1.raw")
    assert_equal @v_qa, @manifest.version("s1.qa")
    assert_equal({ "s1.backup" => @v_backup },
                 @manifest.entry("s1.norm").sources)
    assert_equal @manifest.version("s1.norm"),
                 @manifest.entry("s1.audit").sources["s1.norm"]
    assert_equal @manifest.version("s1.norm"),
                 @manifest.entry("s1.ready").sources["s1.norm"]
    assert_equal @v_qa, @manifest.entry("s1.ready").sources["s1.qa"]
  end

  def test_commit_with_addition_only_keeps_valid_products
    @intake.commit(correction_slip(additions: { "s1.qa" => @v_qa }))

    assert_equal "s1.norm,s1.qa", File.read("s1.ready")
    assert_equal "s1.raw", File.read("s1.norm"),
                 "valid .norm must not be rebuilt"
    assert_equal "s1.norm", File.read("s1.audit"),
                 "valid .audit must not be rebuilt"
  end

  def test_commit_rejects_slip_staled_by_newer_correction_on_disk
    slip = correction_slip(additions: { "s1.qa" => @v_qa })

    File.write("s1.qa", "qa v2") # corrected again after the slip

    assert_raise(Rake::Intake::StaleSlipError) { @intake.commit(slip) }
  end

  def test_commit_rejects_slip_staled_by_newer_recorded_correction
    @intake.receive("s1.qa")
    slip = correction_slip(additions: { "s1.qa" => @v_qa },
                           retractions: { "s1.raw" => @v_raw })

    File.write("s1.raw", "raw v2")
    @intake.receive("s1.raw") # re-corrected after the slip was issued

    assert_raise(Rake::Intake::StaleSlipError) { @intake.commit(slip) }
  end

  def test_precheck_only_touches_the_corrected_station
    File.write("s2.raw", "s2 raw")
    File.write("s2.backup", "s2 backup")
    File.write("s2.alt", "s2 alt")
    @intake.receive("s2.raw")
    @intake.receive("s2.backup")
    @intake.receive("s2.alt")
    @intake.deliver("s2.ready")
    @intake.deliver("s2.audit")
    s2_versions = {}
    @manifest.paths.each do |path|
      s2_versions[path] = @manifest.version(path) if path.start_with?("s2.")
    end

    slip = correction_slip(additions: { "s1.qa" => @v_qa },
                           retractions: { "s1.raw" => @v_raw })
    report = @intake.precheck(slip)

    assert report.entries.all? { |entry| entry.target.start_with?("s1.") },
           "other stations must not be replanned"
    s2_versions.each do |path, version|
      assert_equal version, @manifest.version(path)
    end
  end

  def test_report_renders_the_slip_for_the_operator
    slip = correction_slip(additions: { "s1.qa" => @v_qa },
                           retractions: { "s1.raw" => @v_raw })

    text = @intake.precheck(slip).to_s

    assert_match(/REISSUE s1\.norm <= \[s1\.backup\]/, text)
    assert_match(/source s1\.raw \(version #{@v_raw}\) retracted/, text)
  end
end
