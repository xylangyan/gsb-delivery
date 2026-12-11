# frozen_string_literal: true

require "test_helper"
require "tmpdir"
require "json"
require "stringio"

class ReleaseWorkflowTest < Minitest::Test

  RULES = [
    { id: "com", rule: "com", section: "public", cost: 10 },
    { id: "couk", rule: "co.uk", section: "public", cost: 3 },
    { id: "wck", rule: "*.ck", section: "public", cost: 1 },
    { id: "eck", rule: "!www.ck", section: "public", cost: 5 },
    { id: "blog", rule: "*.blogspot.com", section: "private", cost: 4, source: "hosting-x" },
    { id: "drop", rule: "old.example", section: "public", cost: 1, approved: false }
  ].freeze

  SIGNOFF = [
    { host: "example.com", caliber: "public", suffix: "com", domain: "example.com", registrable: true },
    { host: "verybritish.co.uk", caliber: "public", suffix: "co.uk", domain: "verybritish.co.uk", registrable: true },
    { host: "test.ck", caliber: "public", suffix: "test.ck", domain: nil, registrable: false },
    { host: "www.ck", caliber: "public", suffix: "ck", domain: "www.ck", registrable: true },
    { host: "sub.blogspot.com", caliber: "private", suffix: "sub.blogspot.com", domain: nil, registrable: false },
    { host: "www.sub.blogspot.com", caliber: "private", suffix: "sub.blogspot.com", domain: "www.sub.blogspot.com", registrable: true },
    { host: "blogspot.com", caliber: "public", suffix: "com", domain: "blogspot.com", registrable: true }
  ].freeze

  BATCH = ["WWW.CK", "test.ck", "sub.blogspot.com", "ghost.unknown"].freeze

  def test_run_produces_minimum_cost_book_and_reconciles_every_row
    Dir.mktmpdir do |dir|
      result = PublicSuffix::Release::Runner.call(
        rules: RULES, signoff: SIGNOFF, batch: BATCH, out_dir: dir
      )

      assert result.success, result.report.stuck.map(&:to_h).inspect
      assert result.plan.feasible
      assert_equal 13, result.plan.total_cost
      assert_equal %w[blog couk eck wck], result.plan.selected_ids.sort
      assert_equal 7, result.report.comparisons.size
      assert_equal 7, result.report.matched_count
      assert_empty result.report.stuck

      book_path = File.join(dir, "rulebook.txt")
      assert File.file?(book_path)
      content = File.read(book_path)
      assert_includes content, "===BEGIN ICANN DOMAINS==="
      assert_includes content, "===BEGIN PRIVATE DOMAINS==="
      assert_includes content, "*.blogspot.com"
      refute_includes content, "old.example" # unapproved source rule excluded

      # Both real reading mouths reopen the same finished file.
      readers = PublicSuffix::Release::Classifier.both_from_file(book_path)
      assert_equal "www.ck", readers[:public].classify("www.ck").domain
      assert_equal "sub.blogspot.com", readers[:private].classify("sub.blogspot.com").suffix

      # Every batch name, including rejections and case variants, gets a receipt.
      assert_equal BATCH.size * 2, result.report.batch_receipts.size
      rejected = result.report.batch_receipts.find { |r| r.host == "test.ck" && r.caliber == :public }
      refute rejected.registrable?

      %w[selection.json reconciliation.json receipts.jsonl batch-receipts.jsonl].each do |name|
        assert File.file?(File.join(dir, name)), "missing #{name}"
      end

      report = JSON.parse(File.read(File.join(dir, "reconciliation.json")))
      assert_equal "passed", report["status"]
      assert_equal 13, report["plan"]["total_cost"]
    end
  end

  def test_joint_conflict_fails_with_verifiable_stuck_hosts_and_rules
    conflict_rules = [
      { id: "w1", rule: "region.example", section: "public", cost: 2 },
      { id: "w2", rule: "*.app.region.example", section: "public", cost: 1 }
    ]
    conflict_rows = [
      { host: "app.region.example", caliber: "public", suffix: "region.example",
        domain: "app.region.example", registrable: true },
      { host: "edge.app.region.example", caliber: "public", suffix: "app.region.example",
        domain: "edge.app.region.example", registrable: true }
    ]

    Dir.mktmpdir do |dir|
      result = PublicSuffix::Release::Runner.call(
        rules: conflict_rules, signoff: conflict_rows,
        batch: ["app.region.example", "edge.app.region.example"], out_dir: dir
      )

      refute result.success
      refute result.plan.feasible
      assert File.file?(File.join(dir, "failure-report.json"))
      assert File.file?(File.join(dir, "failure-rulebook.txt"))

      report = JSON.parse(File.read(File.join(dir, "failure-report.json")))
      assert_equal "failed", report["status"]
      stuck_hosts = report["reconciliation"]["stuck_hosts"]
      assert stuck_hosts.size >= 1
      hosts = stuck_hosts.map { |s| s["host"] }
      assert_includes hosts, "app.region.example"
      assert_includes hosts, "edge.app.region.example"

      related_ids = stuck_hosts.flat_map { |s| s["related_rules"].map { |r| r["id"] } }
      assert_includes related_ids, "w1"
      assert_includes related_ids, "w2"

      receipts = File.readlines(File.join(dir, "receipts.jsonl")).map { |line| JSON.parse(line) }
      assert receipts.any? { |r| r["host"] == "app.region.example" && r["registrable"] == false }
    end
  end

  def test_cli_run_exit_codes_and_json_scenario_file
    Dir.mktmpdir do |dir|
      scenario = File.join(dir, "scenario.json")
      File.write(scenario, JSON.generate(rules: RULES, signoff: SIGNOFF, batch: BATCH))
      out = File.join(dir, "out")

      stdout = capture_io { code = PublicSuffix::Release::CLI.start(["run", "--scenario", scenario, "--out", out]) }
      assert_equal 0, stdout[:code]
      assert_includes stdout[:output], "release PASSED"
      assert File.file?(File.join(out, "rulebook.txt"))

      conflict = File.join(dir, "conflict.json")
      File.write(conflict, JSON.generate(
        rules: [
          { id: "w1", rule: "region.example", cost: 2 },
          { id: "w2", rule: "*.app.region.example", cost: 1 }
        ],
        signoff: [
          { host: "app.region.example", suffix: "region.example", domain: "app.region.example", registrable: true },
          { host: "edge.app.region.example", suffix: "app.region.example", domain: "edge.app.region.example", registrable: true }
        ]
      ))
      conflict_out = File.join(dir, "conflict-out")
      captured = capture_io { PublicSuffix::Release::CLI.start(["run", "--scenario", conflict, "--out", conflict_out]) }
      assert_equal 1, captured[:code]
      assert File.file?(File.join(conflict_out, "failure-report.json"))
    end
  end

  def test_cli_receipts_command_emits_all_names_including_rejections
    Dir.mktmpdir do |dir|
      book = File.join(dir, "rulebook.txt")
      File.write(book, PublicSuffix::Release::BookWriter.render(
        [PublicSuffix::Release::RuleSpec.new(id: "wck", pattern: "*.ck", cost: 1),
         PublicSuffix::Release::RuleSpec.new(id: "eck", pattern: "!www.ck", cost: 5)]
      ))
      hosts = File.join(dir, "hosts.txt")
      File.write(hosts, "www.ck\ntest.ck\n")
      out_jsonl = File.join(dir, "receipts.jsonl")

      captured = capture_io do
        code = PublicSuffix::Release::CLI.start(
          ["receipts", "--book", book, "--hosts", hosts, "--format", "jsonl", "--out", out_jsonl]
        )
        assert_equal 0, code
      end

      lines = File.readlines(out_jsonl).map { |line| JSON.parse(line) }
      # 2 hosts x 2 calibers = 4 receipt rows; rejection row preserved.
      assert_equal 4, lines.size
      assert lines.any? { |r| r["host"] == "test.ck" && r["registrable"] == false && r["suffix"] == "test.ck" }
      assert lines.any? { |r| r["host"] == "www.ck" && r["registrable"] == true && r["suffix"] == "ck" }
      refute_includes captured[:output], "error"
    end
  end

  def test_month_end_scale_completes_both_calibers_well_under_30_seconds
    scenario = PublicSuffix::Release::Demo.build_scenario
    assert scenario[:rules].size > 5_000
    assert scenario[:signoff].size > 10_000

    result = PublicSuffix::Release::Runner.call(
      rules: scenario[:rules],
      signoff: scenario[:signoff],
      batch: scenario[:batch],
      out_dir: nil
    )

    assert result.success, result.report.stuck.first&.reason
    assert result.elapsed < 30, "release round took #{result.elapsed}s"
    assert_equal scenario[:signoff].size, result.report.comparisons.size
    assert_equal scenario[:signoff].size, result.report.matched_count
    assert result.plan.total_cost.is_a?(Integer)
    assert result.plan.selected.size.positive?
  end

  private

  def capture_io
    original_stdout = $stdout
    original_stderr = $stderr
    stdout = StringIO.new
    stderr = StringIO.new
    $stdout = stdout
    $stderr = stderr
    code = yield
    { code: code, output: stdout.string, error: stderr.string }
  ensure
    $stdout = original_stdout
    $stderr = original_stderr
  end

end
