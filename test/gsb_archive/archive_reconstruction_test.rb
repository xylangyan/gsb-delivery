# frozen_string_literal: true

# This task-specific suite verifies the standalone gsb_archive toolkit; do not
# let the repository's coverage gate (test/support/simplecov.rb enforces 100%
# for the whole gem when NOCOV is unset) turn a targeted run into a failure.
ENV["NOCOV"] ||= "1"

# Allow direct execution (`ruby test/gsb_archive/archive_reconstruction_test.rb`)
# as well as the repo convention (`ruby -Ilib -Itest ...` / `rake test`).
$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))
$LOAD_PATH.unshift(File.expand_path("..", __dir__))

require "test_helper"
require "tmpdir"
require "json"
require "rbconfig"

require_relative "../../gsb_archive/lib/gsb_archive"

# Regression coverage for the GSB1109-PERSONAL-60099 offline redirect
# reconstruction. Every scenario is replayed through the repository's own
# HTTP::Redirector / HTTP::Request with an in-process synthetic transport;
# no socket or external host is involved.
class GSBArchiveReconstructionTest < Minitest::Test
  ROOT_START = "https://source.invalid/inbox/start"
  ROOT_PACK = "https://source.invalid/pack"
  COLD_START = "https://source.invalid/cold/inbox/start"
  COLD_PACK = "https://source.invalid/cold/pack"
  ALDER_START = "https://alder.invalid/inbox/start"
  ALDER_PACK = "https://alder.invalid/pack"

  ROOT_SHA256 = "b6bbc9c20bc2032938f8b13efa1c8fcfd15eed75321ad8104c3b1a4b4b5c01b6"
  COLD_SHA256 = "a5d38c7cb9d6403b26dd4f9d9758c1122af953d86c760ec9513c03134a050172"
  ALDER_SHA256 = "067721af41fe80dcf80c1ab002cbfd58b5482c8f58a8a8a731ad6c6559987da1"

  ROOT_RECEIPT_SIG = "3dead638058bfe3d399c08480554a53a97a537597464cc7c18f1d06546000699"
  COLD_RECEIPT_SIG = "365073da9d9217cbd63745c4ef65fdd608c53838c62bcd90adb39674a438bc2a"

  def setup
    @audit = GSBArchive::Audit.run
    @archive = @audit.archive
    @replays = @audit.real_replays
    @experiments = @audit.experiment_replays.to_h { |replay| [replay.spec.id, replay] }
    @verdicts = @audit.verdicts.to_h { |verdict| [verdict.report.id, verdict] }
  end

  # -- fixture integrity and signed receipts --------------------------------

  def test_synthetic_body_digests_are_pinned
    assert_equal ROOT_SHA256, GSBArchive.sha256(GSBArchive::Fixture::ROOT_PACK_BODY)
    assert_equal COLD_SHA256, GSBArchive.sha256(GSBArchive::Fixture::COLD_PACK_BODY)
    assert_equal ALDER_SHA256, GSBArchive.sha256(GSBArchive::Fixture::ALDER_PACK_BODY)
  end

  def test_known_final_archive_receipts_verify_offline
    root = @archive.receipt("RCPT-ROOT")
    cold = @archive.receipt("RCPT-COLD")
    alder = @archive.receipt("RCPT-ALDER")

    assert_equal ROOT_RECEIPT_SIG, root.signature
    assert_equal COLD_RECEIPT_SIG, cold.signature
    assert root.valid?
    assert cold.valid?
    assert alder.valid?

    assert root.matches_terminal?("CAP-ROOT-03", ROOT_PACK, ROOT_SHA256)
    assert cold.matches_terminal?("CAP-COLD-02", COLD_PACK, COLD_SHA256)
    refute cold.matches_terminal?("CAP-ROOT-03", ROOT_PACK, ROOT_SHA256)
  end

  # -- the library itself performs the relative resolution -------------------

  def test_request_redirect_uses_current_uri_as_base
    post_start = HTTP::Request.new(verb: :post, uri: ROOT_START)

    see_other_get = post_start.redirect("start", :get)
    assert_equal :get, see_other_get.verb
    assert_equal ROOT_START, see_other_get.uri.to_s

    second_turn = see_other_get.redirect("../pack", :get)
    assert_equal :get, second_turn.verb
    assert_equal ROOT_PACK, second_turn.uri.to_s

    cold_get = HTTP::Request.new(verb: :get, uri: COLD_START)
    assert_equal COLD_PACK, cold_get.redirect("../pack", :get).uri.to_s

    alder_get = HTTP::Request.new(verb: :get, uri: ALDER_START)
    assert_equal ALDER_PACK, alder_get.redirect("../pack", :get).uri.to_s
  end

  # -- main sample chain ------------------------------------------------------

  def test_root_chain_post_303_then_get_same_absolute_address_then_302_pack
    replay = @replays.fetch("REQ-ROOT-01")

    assert replay.completed
    assert_equal 3, replay.hops.size
    assert_equal ["CAP-ROOT-01", "CAP-ROOT-02", "CAP-ROOT-03"],
                 replay.hops.map(&:capture_id)

    first, second, terminal = replay.hops

    assert_equal :post, first.request_verb
    assert_equal ROOT_START, first.request_uri
    assert_equal ROOT_START, first.base_uri
    assert_equal 303, first.status
    assert_equal "start", first.location_raw
    assert_equal :followed, first.decision
    assert_equal :get, first.next_verb
    assert_equal ROOT_START, first.next_uri

    assert_equal :get, second.request_verb
    assert_equal ROOT_START, second.request_uri
    assert_equal ROOT_START, second.base_uri
    assert_equal 302, second.status
    assert_equal "../pack", second.location_raw
    assert_equal :get, second.next_verb
    assert_equal ROOT_PACK, second.next_uri

    assert_equal 200, terminal.status
    assert_equal :stopped, terminal.decision
    assert_includes terminal.stop_reason, "REDIRECT_CODES"

    assert_equal [
      { seq: 1, verb: "POST", uri: ROOT_START, capture_id: "CAP-ROOT-01", status: 303, location: "start" },
      { seq: 2, verb: "GET", uri: ROOT_START, capture_id: "CAP-ROOT-02", status: 302, location: "../pack" },
      { seq: 3, verb: "GET", uri: ROOT_PACK, capture_id: "CAP-ROOT-03", status: 200, location: nil }
    ], replay.request_calls

    assert_equal "CAP-ROOT-03", replay.terminal_capture_id
    assert_equal ROOT_PACK, replay.final_url
    assert_equal ROOT_SHA256, replay.terminal_body_sha256
  end

  def test_second_request_is_get_to_same_absolute_address_not_a_post_replay
    replay = @replays.fetch("REQ-ROOT-01")
    second_call = replay.request_calls[1]

    assert_equal "GET", second_call[:verb]
    assert_equal ROOT_START, second_call[:uri]
    assert_equal "CAP-ROOT-02", second_call[:capture_id]
  end

  # -- independent cold collection -------------------------------------------

  def test_cold_chain_resolves_identical_relative_pack_under_cold_prefix
    replay = @replays.fetch("REQ-COLD-01")

    assert replay.completed
    assert_equal 2, replay.hops.size
    first, terminal = replay.hops

    assert_equal :get, first.request_verb
    assert_equal COLD_START, first.request_uri
    assert_equal COLD_START, first.base_uri
    assert_equal 302, first.status
    assert_equal "../pack", first.location_raw
    assert_equal :get, first.next_verb
    assert_equal COLD_PACK, first.next_uri

    assert_equal 200, terminal.status
    assert_equal "CAP-COLD-02", replay.terminal_capture_id
    assert_equal COLD_PACK, replay.final_url
    assert_equal COLD_SHA256, replay.terminal_body_sha256
  end

  def test_alder_candidate_chain_is_another_complete_pack_match
    replay = @replays.fetch("REQ-ALDER-01")

    assert replay.completed
    assert_equal ALDER_PACK, replay.hops.first.next_uri
    assert_equal "CAP-ALDER-02", replay.terminal_capture_id
    assert_equal ALDER_SHA256, replay.terminal_body_sha256
  end

  # -- strict / non-strict 303 -> 302 experiments -----------------------------

  def test_strict_302_swap_raises_state_error_and_never_sends_the_get
    replay = @experiments.fetch("EXP-STRICT-ROOT-302")

    refute replay.completed
    assert_kind_of HTTP::StateError, replay.error
    assert_includes replay.error.message, "302"
    assert_equal 1, replay.request_calls.size

    only_call = replay.request_calls.first
    assert_equal "POST", only_call[:verb]
    assert_equal ROOT_START, only_call[:uri]
    assert_equal "EXP-CAP-ROOT-01-302", only_call[:capture_id]

    hop = replay.hops.first
    assert_equal :stopped, hop.decision
    assert_nil hop.next_uri
    assert_nil hop.next_verb
    assert_includes hop.stop_reason, "strict=true"
    assert_includes hop.stop_reason, "UNSAFE_VERBS"
    assert_includes hop.stop_reason, "那个 GET 本次没有发出"
    assert_equal "HTTP::StateError", hop.error_class
  end

  def test_non_strict_302_swap_downgrades_post_to_get_and_follows_to_root_pack
    replay = @experiments.fetch("EXP-LAX-ROOT-302")

    assert replay.completed
    assert_nil replay.error
    assert_equal 3, replay.request_calls.size

    first_hop = replay.hops.first
    assert_equal 302, first_hop.status
    assert_equal "start", first_hop.location_raw
    assert_equal :post, first_hop.request_verb
    assert_equal :followed, first_hop.decision
    assert_equal :get, first_hop.next_verb
    assert_equal ROOT_START, first_hop.next_uri

    assert_equal [
      ["POST", ROOT_START, "EXP-CAP-ROOT-01-302"],
      ["GET", ROOT_START, "CAP-ROOT-02"],
      ["GET", ROOT_PACK, "CAP-ROOT-03"]
    ], replay.request_calls.map { |call| [call[:verb], call[:uri], call[:capture_id]] }

    assert_equal "CAP-ROOT-03", replay.terminal_capture_id
    assert_equal ROOT_SHA256, replay.terminal_body_sha256
  end

  # -- capture number single-use invariant -----------------------------------

  def test_capture_registry_rejects_second_real_initiation
    registry = GSBArchive::UseRegistry.new
    error = registry.reject_second_real_claim("CAP-ROOT-01", "REQ-ROOT-01", "REQ-COLD-01")

    assert_kind_of GSBArchive::CaptureReuseError, error
    assert_includes error.message, "CAP-ROOT-01"
    assert_includes error.message, "REQ-COLD-01"
    assert_equal "REQ-ROOT-01", registry.owner_of("CAP-ROOT-01")

    # The same real initiation re-checking its own capture is idempotent.
    registry.checkout("CAP-ROOT-01", "REQ-ROOT-01", real: true)
  end

  def test_archive_table_rejects_one_capture_owned_by_two_initiations
    capture = GSBArchive::Capture.new(
      id: "CAP-DUP", receiver: "https://dup.invalid", status: 200,
      body: "x", kind: GSBArchive::Capture::KIND_REAL
    )
    route = GSBArchive::RouteBinding.new(verb: :get, uri: "https://dup.invalid/x", capture_id: "CAP-DUP")
    initiation_a = GSBArchive::Initiation.new(
      id: "REQ-A", label: "a", receiver: "https://dup.invalid",
      verb: :get, uri: "https://dup.invalid/x", routes: [route]
    )
    initiation_b = GSBArchive::Initiation.new(
      id: "REQ-B", label: "b", receiver: "https://dup.invalid",
      verb: :get, uri: "https://dup.invalid/x", routes: [route]
    )

    assert_raises(GSBArchive::CaptureOwnershipConflict) do
      GSBArchive::Archive.new(
        captures: { "CAP-DUP" => capture },
        initiations: { "REQ-A" => initiation_a, "REQ-B" => initiation_b },
        receipts: {}, reports: {}, experiment_specs: []
      )
    end
  end

  def test_offline_double_refuses_any_unscripted_request
    archive = GSBArchive::Fixture.build
    transport = GSBArchive::OfflineTransport.new(
      archive, [], registry: GSBArchive::UseRegistry.new,
      actor_id: "TEST", real_run: false
    )
    request = HTTP::Request.new(verb: :get, uri: "https://should-not-be-contacted.invalid/")

    error = assert_raises(GSBArchive::UnexpectedOfflineRequest) { transport.exchange(request) }
    assert_includes error.message, "未脚本化请求"
    assert_empty transport.calls
  end

  # -- report attribution -----------------------------------------------------

  def test_reports_are_attributed_by_chain_plus_signed_digest_not_url_shape
    assert_equal GSBArchive::ReportVerdict::VERDICT_ATTRIBUTED, @verdicts["RIBO-01"].verdict
    assert_equal "REQ-ROOT-01", @verdicts["RIBO-01"].chosen.initiation_id

    assert_equal GSBArchive::ReportVerdict::VERDICT_ATTRIBUTED, @verdicts["RIBO-02"].verdict
    assert_equal "REQ-COLD-01", @verdicts["RIBO-02"].chosen.initiation_id
    assert_equal "CAP-COLD-02", @verdicts["RIBO-02"].chosen.replay.terminal_capture_id

    assert_equal GSBArchive::ReportVerdict::VERDICT_ATTRIBUTED, @verdicts["RIBO-03"].verdict
    assert_equal "REQ-ROOT-01", @verdicts["RIBO-03"].chosen.initiation_id

    ambiguous = @verdicts["RIBO-04"]
    assert_equal GSBArchive::ReportVerdict::VERDICT_AMBIGUOUS, ambiguous.verdict
    assert_nil ambiguous.chosen
    assert_equal %w[REQ-ROOT-01 REQ-COLD-01 REQ-ALDER-01],
                 ambiguous.url_matches.map(&:initiation_id)
  end

  def test_bare_pack_reports_carry_both_action_sequences_before_verdict
    ribo02 = @verdicts["RIBO-02"]
    assert_equal 2, ribo02.url_matches.size

    trace = ribo02.to_h
    assert_equal 2, trace[:action_sequences].size
    root_actions, cold_actions = trace[:action_sequences]
    assert_includes root_actions.join("\n"), "POST #{ROOT_START}"
    assert_includes root_actions.join("\n"), "→ 下一跳 GET #{ROOT_PACK}"
    assert_includes cold_actions.join("\n"), "GET #{COLD_START}"
    assert_includes cold_actions.join("\n"), "→ 下一跳 GET #{COLD_PACK}"
  end

  def test_url_only_swapped_combination_is_excluded_by_signed_digests
    analysis = @audit.swap_analysis

    truth = analysis[:rows].find { |row| row[:all_receipts_valid] }
    assert_equal(
      { "RIBO-02" => "REQ-COLD-01", "RIBO-03" => "REQ-ROOT-01" },
      truth[:assignment]
    )

    swapped = analysis[:url_only_swapped_row]
    assert_equal(
      { "RIBO-02" => "REQ-ROOT-01", "RIBO-03" => "REQ-COLD-01" },
      swapped[:assignment]
    )
    refute swapped[:all_digests_match]

    checks = swapped[:checks].to_h { |check| [check[:report_id], check] }
    refute checks["RIBO-02"][:digest_match]
    assert_equal COLD_SHA256, checks["RIBO-02"][:registered_digest]
    assert_equal ROOT_SHA256, checks["RIBO-02"][:chain_digest]
    refute checks["RIBO-03"][:digest_match]
  end

  def test_guard_self_check_is_recorded_in_audit_result
    assert_kind_of GSBArchive::CaptureReuseError, @audit.guard_reuse_error
    trace = @audit.to_h
    assert trace[:single_use_guard_self_check][:rejected]
    assert_equal "GSBArchive::CaptureReuseError", trace[:single_use_guard_self_check][:error_class]
  end

  # -- rendered report and CLI -------------------------------------------------

  def test_rendered_markdown_contains_every_required_record
    markdown = GSBArchive::Report.render(@audit)

    [
      "strict=true", "max_hops=5",
      "REQ-ROOT-01", "REQ-COLD-01", "REQ-ALDER-01",
      "CAP-ROOT-01", "CAP-ROOT-02", "CAP-ROOT-03",
      "CAP-COLD-01", "CAP-COLD-02", "CAP-ALDER-01", "CAP-ALDER-02",
      "EXP-CAP-ROOT-01-302",
      "303", "302", "Location", "start", "../pack",
      ROOT_START, ROOT_PACK, COLD_START, COLD_PACK, ALDER_PACK,
      "RCPT-ROOT", "RCPT-COLD", "RCPT-ALDER",
      "can't follow 302 Found redirect",
      "那个 GET 本次没有发出",
      "不直接猜",
      "RIBO-02", "RIBO-03", "RIBO-04",
      "URL-only 最可能猜中的互换组合"
    ].each { |needle| assert_includes markdown, needle }
  end

  def test_cli_writes_json_trace_and_markdown_without_network
    runner = File.expand_path("../../gsb_archive/run_audit.rb", __dir__)
    Dir.mktmpdir("gsb-archive-cli-") do |tmp|
      json_path = File.join(tmp, "trace.json")
      report_path = File.join(tmp, "RECONSTRUCTION.md")
      out_dir = File.join(tmp, "out")

      status = system(
        RbConfig.ruby, runner,
        "--out", out_dir, "--report", report_path, "--json", json_path
      )
      assert status, "CLI exited non-zero"

      assert File.file?(json_path)
      assert File.file?(report_path)
      trace = JSON.parse(File.read(json_path))

      assert_equal 0, trace["network_requests"]
      verdicts = trace["verdicts"].to_h { |verdict| [verdict["report"]["id"], verdict["verdict"]] }
      assert_equal "attributed", verdicts["RIBO-01"]
      assert_equal "attributed", verdicts["RIBO-02"]
      assert_equal "attributed", verdicts["RIBO-03"]
      assert_equal "ambiguous_multiple_bodies", verdicts["RIBO-04"]

      strict_exp = trace["experiment_replays"].find { |replay| replay["scenario"]["id"] == "EXP-STRICT-ROOT-302" }
      assert_equal false, strict_exp["completed"]
      assert_equal "HTTP::StateError", strict_exp["error_class"]
      assert_equal 1, strict_exp["request_calls"].size

      markdown = File.read(report_path)
      assert_includes markdown, "RIBO-02"
      assert_includes markdown, COLD_PACK
    end
  end
end
