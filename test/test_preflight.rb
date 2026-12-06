# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))

require "test/unit"
require "open3"
require "json"
require "fileutils"
require "digest"
require "tmpdir"
require_relative "../lib/open3/preflight"
require_relative "../preflight/support/markers"

class TestOpen3PreflightAcceptance < Test::Unit::TestCase
  MARKERS = Open3::Preflight::PortMarkers

  def setup
    @workdir = Dir.mktmpdir("gsb-preflight-test-")
  end

  def teardown
    FileUtils.rm_rf(@workdir) if @workdir && File.directory?(@workdir)
  end

  def build_default_scenario(workdir = @workdir)
    Open3::Preflight.default_scenario(workdir: workdir)
  end

  def run_default_report(workdir = @workdir)
    scenario = build_default_scenario(workdir)
    report = Open3::Preflight.run(scenario)
    [scenario, report]
  end

  def result_for(report, id)
    report.results.find { |r| r.candidate.id == id } or raise "missing candidate #{id}"
  end

  # The shipped narrative scenario selects the cheapest configuration that
  # passes real Open3 behaviour: the three independently-identity receivers.
  def test_selects_cheapest_passing_isolated_configuration
    _scenario, report = run_default_report
    assert_equal true, report.signed
    assert_equal "correct-isolated", report.chosen

    winner = report.chosen_result
    assert_equal 6, winner.candidate.cost
    assert_equal [], winner.reject_codes

    report.results.each do |result|
      next if result.candidate.id == "correct-isolated"
      assert_false result.pass?, "#{result.candidate.id} must be rejected"
      assert_false result.reject_codes.empty?
    end

    costs = report.results.select(&:pass?).map { |r| r.candidate.cost }
    assert_equal [6], costs
  end

  # 甲: a stage's err following its own actual stdout port puts diagnostic
  # bytes into the downstream body and the final product.
  def test_jia_err_follows_own_out_leaks_diagnostic_bytes_into_product
    _scenario, report = run_default_report
    jia = result_for(report, "jia-leak")

    assert_includes jia.reject_codes, "err_follows_own_out"
    assert_includes jia.reject_codes, "diagnostic_leak"
    assert_includes jia.reject_codes, "product_mismatch"

    fetch_marker = MARKERS.diagnostic_markers["fetch"]
    assert_includes jia.product.bytes, fetch_marker
    assert_equal MARKERS.clean_product.bytesize + MARKERS.diagnostic_bytes("fetch").bytesize,
                 jia.product.length

    finding = jia.findings.find { |f| f.code == "diagnostic_leak" && f.stage_id == "fetch" }
    assert_not_nil finding
    assert_equal [jia.product.bytes.index(fetch_marker)], finding.evidence[:offsets]

    # The two correctly-routed sibling diagnostics still reach their own pieces.
    assert_equal MARKERS.diagnostic_bytes("align"), jia.receiver_bytes["align_err"].bytes
    assert_equal MARKERS.diagnostic_bytes("pack"), jia.receiver_bytes["pack_err"].bytes

    # All three stages really ran and exited 0 under native spawn.
    assert_equal %w[fetch align pack], jia.statuses.map(&:stage_id)
    assert_true jia.statuses.all? { |s| s.success && s.exitstatus == 0 }
  end

  # 乙A: a dup of the first receiver shares one open file description and
  # write offset, so two receiver names collapse into one write position.
  def test_yi_dup_shared_position_collapses_two_pieces_into_one
    _scenario, report = run_default_report
    yi = result_for(report, "yi-dup")

    assert_includes yi.reject_codes, "receiver_shared_position"
    audit_finding = yi.findings.find { |f| f.code == "receiver_shared_position" }
    assert_includes audit_finding.message, "dup"

    groups = report.identity[:position_groups]
    assert_includes groups, %w[fetch_err align_dup]

    fetch_info = report.given_handles.find { |h| h.slot_id == "fetch_err" }
    dup_info = report.given_handles.find { |h| h.slot_id == "align_dup" }
    assert_not_equal fetch_info.fileno, dup_info.fileno
    assert_equal fetch_info.inode_group, dup_info.inode_group
    assert_equal "dup_shared_write_position",
                 report.identity[:classifications].find { |c| c[:slot] == "align_dup" }[:topology]

    # Both logical slots read back the same merged stream: the two diagnostics
    # are written at one shared advancing offset, so both byte strings survive
    # but in scheduling order. The two names have collapsed into one sink.
    merged = yi.receiver_bytes["fetch_err"].bytes
    assert_equal merged, yi.receiver_bytes["align_dup"].bytes
    assert_equal MARKERS.diagnostic_bytes("fetch").bytesize +
                 MARKERS.diagnostic_bytes("align").bytesize, merged.bytesize
    assert_includes merged, MARKERS.diagnostic_bytes("fetch")
    assert_includes merged, MARKERS.diagnostic_bytes("align")
    assert_equal 1, merged.scan(MARKERS.diagnostic_markers["fetch"]).size
    assert_equal 1, merged.scan(MARKERS.diagnostic_markers["align"]).size
  end

  # 乙B: two independently opened handles to the same file have independent
  # offsets; overwriting loses bytes and two names are not two receivers.
  def test_yi_independent_same_file_handles_overwrite_and_lose_bytes
    _scenario, report = run_default_report
    yi = result_for(report, "yi-independent")

    assert_includes yi.reject_codes, "receiver_same_inode_independent"
    assert_includes yi.reject_codes, "diagnostic_bytes_mismatch"

    indep = report.given_handles.find { |h| h.slot_id == "align_indep" }
    fetch = report.given_handles.find { |h| h.slot_id == "fetch_err" }
    assert_equal fetch.inode_group, indep.inode_group
    assert_equal "same_file_independent_offsets",
                 report.identity[:classifications].find { |c| c[:slot] == "align_indep" }[:topology]

    # Two independent descriptions both start at offset 0 and write equal
    # length markers, so the last writer wins and one diagnostic is lost.
    # Scheduling decides which marker survives; the topology verdict is
    # deterministic and both slot names read the same overwritten file.
    shared_content = yi.receiver_bytes["fetch_err"].bytes
    assert_equal shared_content, yi.receiver_bytes["align_indep"].bytes
    survivors = [MARKERS.diagnostic_bytes("fetch"), MARKERS.diagnostic_bytes("align")]
    assert_includes survivors, shared_content
    assert_equal 18, shared_content.bytesize
    assert_false shared_content.include?(MARKERS.diagnostic_markers["fetch"]) &&
                 shared_content.include?(MARKERS.diagnostic_markers["align"])
  end

  # The child-port cross cycle is exactly what native spawn rejects.
  def test_cycle_candidate_is_reported_as_native_spawn_rejection
    _scenario, report = run_default_report
    cycle = result_for(report, "cycle-swap")

    assert_includes cycle.reject_codes, "redirect_cycle"
    assert_not_nil cycle.native_spawn_error
    assert_match(/cyclic child fd redirection from 2/, cycle.native_spawn_error[:message])

    cycle_finding = cycle.findings.find { |f| f.code == "redirect_cycle" }
    assert_match(/fd2\(:err\) -> fd1\(:out\) -> fd2\(:err\)|fd1\(:out\) -> fd2\(:err\) -> fd1\(:out\)/,
                 cycle_finding.evidence[:cycle_path])
  end

  # The retained parent write end starves the last stage of EOF; the
  # preflight must time out, then show completion only after the close.
  def test_eof_retained_parent_write_end_blocks_last_stage
    _scenario, report = run_default_report
    eof = result_for(report, "eof-retain")

    assert_includes eof.reject_codes, "eof_starvation"
    assert_false eof.eof_reached
    assert_true eof.timed_out
    assert_true eof.corrective_close
    assert_includes eof.fd_events, eof.fd_events.find { |e| e.include?("KEPT parent extra pipe write end") }

    # After the corrective close the pipeline drains and every stage exits 0.
    assert_equal %w[fetch align pack], eof.statuses.map(&:stage_id)
    assert_true eof.statuses.all? { |s| s.success && s.exitstatus == 0 }
    assert_equal MARKERS.clean_product, eof.product.bytes
  end

  # The signed winner reports exact product and raw per-stage diagnostics with
  # distinct handle identities and all-zero statuses.
  def test_winner_report_contains_handles_positions_statuses_and_raw_bytes
    _scenario, report = run_default_report
    winner = report.chosen_result

    assert_equal MARKERS.clean_product, winner.product.bytes
    %w[fetch align pack].each do |role|
      slot = "#{role}_err"
      assert_equal MARKERS.diagnostic_bytes(role), winner.receiver_bytes[slot].bytes
    end
    assert_equal [0, 0, 0], winner.statuses.map(&:exitstatus)
    assert_true winner.statuses.all?(&:success)

    inode_groups = winner.trial_handles.group_by(&:inode_group)
    assert_equal 3, inode_groups.size
    assert_equal 3, winner.trial_handles.count { |h| h.source == "replica" }
    assert_true winner.trial_handles.all? { |h| h.position_after == 18 }

    # JSON report is fully serializable and carries the same contract.
    json = JSON.generate(report.to_h)
    parsed = JSON.parse(json)
    assert_equal "correct-isolated", parsed["chosen"]
    assert_true parsed["signed"]
    assert_equal 7, parsed["candidates"].size
  end

  # A failing preflight must never truncate or rewrite the given formal
  # receiver pieces; their seed bytes and hashes survive the whole search.
  def test_formal_receivers_are_never_truncated_or_written
    workdir = Dir.mktmpdir("gsb-formal-")
    begin
      scenario = Open3::Preflight.default_scenario(workdir: workdir)
      formal_paths = scenario.receivers.map(&:formal_path).compact.uniq
      assert_equal 3, formal_paths.size

      # The cross-check receiver group has byte-identical content but three
      # distinct file identities (dev:inode): content/path matching alone must
      # never treat them as the same piece.
      contents = formal_paths.map { |path| File.binread(path) }
      inodes = formal_paths.map { |path| File.stat(path).ino }
      assert_equal 1, contents.uniq.size
      assert_equal 3, inodes.uniq.size

      before = formal_paths.to_h { |p| [p, Digest::SHA256.file(p).hexdigest] }

      report = Open3::Preflight.run(scenario)
      assert_true report.signed # the search still finds the winner among failures

      formal_paths.each do |path|
        assert_equal before[path], Digest::SHA256.file(path).hexdigest,
                     "formal receiver changed during preflight: #{path}"
        assert_equal Open3::Preflight::DefaultScenario::SEED_CONTENT, File.binread(path)
      end
    ensure
      Open3::Preflight::DefaultScenario.close_formal_handles!(scenario) rescue nil
      FileUtils.rm_rf(workdir)
    end
  end

  # If every candidate fails, the report is unsigned and formal pieces are
  # still untouched.
  def test_all_candidates_failing_is_unsigned_and_safe
    workdir = Dir.mktmpdir("gsb-allfail-")
    begin
      formal = File.join(workdir, "formal.recv")
      seed = "FORMAL-DO-NOT-TOUCH\n"
      File.binwrite(formal, seed)

      scenario = Open3::Preflight::ScenarioDSL.build("all-fail") do
        timeout 5.0
        stage "fetch", label: "取料",
              command: [RbConfig.ruby, File.expand_path("../preflight/support/port_stage.rb", __dir__), "fetch"],
              expected_diagnostic: MARKERS.diagnostic_bytes("fetch")
        receiver "formal_fetch", label: "正式取料接收件", formal_path: formal, seed: seed
        candidate "cycle-only", cost: 1, label: "唯一候选是同段 out/err 互指环" do |c|
          c.redirect "fetch", :out, [:child, :err]
          c.redirect "fetch", :err, [:child, :out]
        end
      end

      before_hash = Digest::SHA256.file(formal).hexdigest
      report = Open3::Preflight.run(scenario, workdir: File.join(workdir, "run"))
      assert_false report.signed
      assert_nil report.chosen
      assert_includes report.results.first.reject_codes, "redirect_cycle"
      assert_equal before_hash, Digest::SHA256.file(formal).hexdigest
      assert_equal seed, File.binread(formal)
    ensure
      FileUtils.rm_rf(workdir)
    end
  end

  # The CLI entry point runs the built-in scenario and emits a parseable JSON
  # report with exit status 0 on success.
  def test_cli_json_entrypoint
    bin = File.expand_path("../bin/preflight", __dir__)
    out, err, status = Open3.capture3(RbConfig.ruby, bin, "--workdir=#{@workdir}/cli", "--json")
    assert_true status.success?, "CLI failed: #{err}"
    data = JSON.parse(out)
    assert_true data["signed"]
    assert_equal "correct-isolated", data["chosen"]
    assert_equal 7, data["candidates"].size
    codes = data["candidates"].to_h { |c| [c["id"], c["reject_codes"]] }
    assert_includes codes["jia-leak"], "diagnostic_leak"
    assert_includes codes["yi-dup"], "receiver_shared_position"
    assert_includes codes["yi-independent"], "receiver_same_inode_independent"
    assert_includes codes["cycle-swap"], "redirect_cycle"
    assert_includes codes["eof-retain"], "eof_starvation"
  end

  # Declarative JSON scenario input with encoded child refs and receiver
  # bindings drives the same engine and selects the good configuration.
  def test_json_scenario_loader_and_search
    script = File.expand_path("../preflight/support/port_stage.rb", __dir__)
    json_path = File.join(@workdir, "scenario.json")
    scenario_data = {
      "name" => "json-driven",
      "timeout" => 6,
      "eof_timeout" => 1.0,
      "expected_product_hex" => MARKERS.clean_product.unpack1("H*"),
      "diagnostic_markers" => {
        "fetch" => MARKERS.diagnostic_markers["fetch"],
        "align" => MARKERS.diagnostic_markers["align"],
        "pack" => MARKERS.diagnostic_markers["pack"]
      },
      "stages" => %w[fetch align pack].map do |role|
        {
          "id" => role, "label" => role,
          "command" => [RbConfig.ruby, script, role],
          "expected_diagnostic" => MARKERS.diagnostic_bytes(role)
        }
      end,
      "receivers" => %w[fetch_err align_err pack_err].map { |id| { "id" => id, "label" => id } },
      "candidates" => [
        {
          "id" => "bad-leak", "cost" => 1, "label" => "json 甲泄漏",
          "stages" => { "fetch" => { "err" => [":child", ":out"] } }
        },
        {
          "id" => "good-isolated", "cost" => 5, "label" => "json 正确隔离",
          "stages" => {
            "fetch" => { "err" => { "receiver" => "fetch_err" } },
            "align" => { "err" => { "receiver" => "align_err" } },
            "pack" => { "err" => { "receiver" => "pack_err" } }
          }
        }
      ]
    }
    File.write(json_path, JSON.pretty_generate(scenario_data))

    scenario = Open3::Preflight.load_scenario(json_path)
    assert_equal 3, scenario.stages.size
    decoded = scenario.candidate("bad-leak").redirects_for("fetch")[:err]
    assert_equal [:child, :out], decoded

    report = Open3::Preflight.run(scenario, workdir: File.join(@workdir, "json-run"))
    assert_true report.signed
    assert_equal "good-isolated", report.chosen
    bad = result_for(report, "bad-leak")
    assert_includes bad.reject_codes, "err_follows_own_out"
    good = report.chosen_result
    assert_equal MARKERS.clean_product, good.product.bytes
    %w[fetch align pack].each do |role|
      assert_equal MARKERS.diagnostic_bytes(role), good.receiver_bytes["#{role}_err"].bytes
    end
  end

  # The winning redirect plan also runs through the shipped Open3 gem's
  # pipeline_rw (the same native pipeline path the brief names).
  def test_winner_plan_runs_through_real_open3_pipeline
    dir = Dir.mktmpdir("gsb-open3-")
    begin
      script = File.expand_path("../preflight/support/port_stage.rb", __dir__)
      receiver_paths = {}
      receiver_ios = {}
      %w[fetch align pack].each do |role|
        path = File.join(dir, "#{role}.err")
        receiver_paths[role] = path
        receiver_ios[role] = File.open(path, "w")
      end

      specs = %w[fetch align pack].map do |role|
        [RbConfig.ruby, script, role, { err: receiver_ios[role] }]
      end
      first_stdin, last_stdout, wait_threads = Open3.pipeline_rw(*specs)
      first_stdin.close
      product = last_stdout.read
      last_stdout.close
      wait_threads.each(&:join)
      receiver_ios.each_value(&:close)

      assert_equal MARKERS.clean_product, product
      wait_threads.each do |thread|
        assert_true thread.value.success?, thread.value.inspect
      end
      %w[fetch align pack].each do |role|
        assert_equal MARKERS.diagnostic_bytes(role), File.binread(receiver_paths[role])
      end
    ensure
      receiver_ios.each_value { |io| io.close rescue nil }
      FileUtils.rm_rf(dir)
    end
  end
end

class TestIdentityAuditPrimitives < Test::Unit::TestCase
  def test_dup_and_independent_open_topology_classification
    dir = Dir.mktmpdir("gsb-identity-")
    begin
      path = File.join(dir, "shared.err")
      File.binwrite(path, "SEED\n")
      base = File.open(path, "r+")
      dup_handle = base.dup
      independent = File.open(path, "r+")
      other = File.open(File.join(dir, "other.err"), "w")

      audit = Open3::Preflight::IdentityAudit.new
      assert_true audit.shared_position?(base, dup_handle)
      assert_false audit.shared_position?(base, independent)
      assert_false audit.shared_position?(base, other)

      slot_base = Open3::Preflight::ReceiverSlot.new("base", label: "base", io: base)
      slot_dup = Open3::Preflight::ReceiverSlot.new("dup", label: "dup", io: dup_handle, dup_of: "base")
      slot_indep = Open3::Preflight::ReceiverSlot.new("indep", label: "indep", io: independent, same_path_as: "base")
      slot_other = Open3::Preflight::ReceiverSlot.new("other", label: "other", io: other)

      audit.audit_slots([slot_base, slot_dup, slot_indep, slot_other], source: :given)
      topo = audit.classifications.to_h { |c| [c[:slot], c[:topology]] }
      assert_equal "dup_shared_write_position", topo["base"]
      assert_equal "dup_shared_write_position", topo["dup"]
      assert_equal "same_file_independent_offsets", topo["indep"]
      assert_equal "distinct_file_identity", topo["other"]

      findings = audit.findings_for_bindings(%w[base dup], source: :given)
      assert_equal "receiver_shared_position", findings.first[:code]

      findings_indep = audit.findings_for_bindings(%w[base indep], source: :given)
      assert_equal "receiver_same_inode_independent", findings_indep.first[:code]

      # Positions were restored by the non-destructive probe.
      assert_equal 0, base.pos
      assert_equal 0, dup_handle.pos
      assert_equal 0, independent.pos
    ensure
      [base, dup_handle, independent, other].each { |io| io.close rescue nil }
      FileUtils.rm_rf(dir)
    end
  end

  def test_redirect_graph_detects_child_port_cycle_and_own_out_reference
    cycle = Open3::Preflight::RedirectGraph.analyze_stage(
      in: :pipeline_in, out: [:child, :err], err: [:child, :out]
    )
    assert_not_nil cycle[:cycle]
    assert_match(/->/, cycle[:cycle_path])

    leak = Open3::Preflight::RedirectGraph.analyze_stage(
      in: :pipeline_in, out: :pipeline_out, err: [:child, :out]
    )
    assert_true leak[:err_follows_own_out]
    assert_nil leak[:cycle]

    clean = Open3::Preflight::RedirectGraph.analyze_stage(
      in: :pipeline_in, out: :pipeline_out, err: :receiver_io
    )
    assert_false clean[:err_follows_own_out]
    assert_nil clean[:cycle]
  end
end
