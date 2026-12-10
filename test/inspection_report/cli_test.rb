# frozen_string_literal: true

require "stringio"
require "open3"
require_relative "test_helper"
require_relative "../../lib/inspection_report/cli"

class CliTest < Minitest::Test
  include InspectionReportTestSupport

  def setup
    @temp_dirs = []
    @bin = File.join(REPO_ROOT, "bin", "inspection-report")
  end

  def teardown
    @temp_dirs.each { |dir| FileUtils.remove_entry(dir) }
  end

  def temp_dir
    dir = Dir.mktmpdir("gsb-cli-")
    @temp_dirs << dir
    dir
  end

  def capture_stdout
    original_stdout = $stdout
    output = StringIO.new
    $stdout = output
    yield
    output.string
  ensure
    $stdout = original_stdout
  end

  def run_cli(*argv)
    capture_stdout { InspectionReport::CLI.run(argv) }
  end

  def test_bin_reports_version_under_plain_ruby
    output, status = Open3.capture2e(RbConfig.ruby, @bin, "--version")
    assert_predicate status, :success?, output
    assert_equal "1.0.0\n", output
  end

  def test_demo_command_writes_versions_reports_and_diff
    dir = temp_dir
    out_dir = File.join(dir, "out")
    store_dir = File.join(dir, "store")

    output = run_cli("demo", "--out", out_dir, "--store", store_dir)

    assert_includes output, "通过=1003"
    assert_includes output, "待核=1"
    assert_includes output, "退回=2"
    assert_includes output, "通过=1006"
    assert_includes output, "SEG-NOH, SEG-OVER, SEG-RANGE"
    assert File.file?(File.join(out_dir, "version-1.txt"))
    assert File.file?(File.join(out_dir, "version-1.yaml"))
    assert File.file?(File.join(out_dir, "version-1.json"))
    assert File.file?(File.join(out_dir, "version-2.txt"))
    assert File.file?(File.join(out_dir, "diff-1-2.txt"))
    assert File.file?(File.join(store_dir, "versions", "1.yaml"))
    assert File.file?(File.join(store_dir, "versions", "2.yaml"))

    report_v1 = File.read(File.join(out_dir, "version-1.txt"))
    assert_includes report_v1, "厂房巡检 · 通行稽核班报"
    assert_includes report_v1, "COND-SEG-A-mileage"
  end

  def test_run_batch_then_show_segment_and_json_diff
    dir = temp_dir
    store_dir = File.join(dir, "store")
    out_dir = File.join(dir, "out")

    run_output = run_cli("run", "--batch", EXAMPLE_BATCH, "--store", store_dir, "--out", out_dir)
    assert_includes run_output, "v1 初版班报: 通过=3 待核=1 退回=2 合计=6"
    assert_includes run_output, "v2 补签生效版: 通过=6 待核=0 退回=0 合计=6"
    assert_includes run_output, "已存档 2 版"

    show_yaml = run_cli("show", "--store", store_dir, "--version", "2",
                        "--segment", "SEG-NOH", "--format", "yaml")
    segment_data = InspectionReport.yaml_load(show_yaml)
    assert_equal "SEG-NOH", segment_data["segment"]
    assert_equal "pass", segment_data["status"]

    show_text = run_cli("show", "--store", store_dir, "--version", "1", "--segment", "SEG-OVER")
    assert_includes show_text, "[退回] SEG-OVER"
    assert_includes show_text, "P-O2 工位=ST-203"

    diff_json = run_cli("diff", "--store", store_dir, "--from", "1", "--to", "2", "--format", "json")
    diff_data = JSON.parse(diff_json)
    assert_equal %w[SEG-NOH SEG-OVER SEG-RANGE],
                 diff_data["segment_changes"].map { |change| change["segment"] }

    list_output = run_cli("list", "--store", store_dir)
    assert_includes list_output, "v1 初版班报"
    assert_includes list_output, "v2 补签生效版"
  end

  def test_build_single_packet_as_json
    output = run_cli("build", "--packet", File.join(EXAMPLE_BATCH, "intake-v1"),
                      "--id", "9", "--format", "json")
    data = JSON.parse(output)
    assert_equal "9", data["id"]
    assert_equal 6, data["counts"]["total"]
    assert_equal 3, data["counts"]["pass"]
    assert_equal 1, data["counts"]["pending"]
    assert_equal 2, data["counts"]["returned"]
  end

  def test_subprocess_bin_can_show_stored_version
    dir = temp_dir
    store_dir = File.join(dir, "store")
    run_cli("run", "--batch", EXAMPLE_BATCH, "--store", store_dir, "--out", File.join(dir, "out"))

    output, status = Open3.capture2e(RbConfig.ruby, @bin, "diff",
                                     "--store", store_dir, "--from", "1", "--to", "2")
    assert_predicate status, :success?, output
    assert_includes output, "班报版本核对：v1 → v2"
    assert_includes output, "SEG-RANGE"
  end
end
