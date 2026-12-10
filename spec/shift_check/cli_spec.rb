# frozen_string_literal: true

require_relative "../spec_helper"
require "open3"

RSpec.describe "bin/shift-check CLI" do
	def run_cli(*arguments)
		output, status = Open3.capture2e(RbConfig.ruby, BIN_PATH, *arguments)
		[output, status]
	end

	it "prints version" do
		expect(ShiftCheck::CLI.start(["version"])).to eq(0)
	end

	it "runs the demo case end to end and writes the layer reports" do
		with_tmp_out do |out|
			output, status = run_cli("run", "--case", FIXTURE_CASE, "--out", out)
			expect(status.exitstatus).to eq(0), output
			expect(output).to include("正式回单行 1", "见证 2", "抵触回执 R4")

			report = JSON.parse(File.read(File.join(out, "layers", "original", "report.json")))
			expect(report["case_id"]).to eq("GSB1109-PERSONAL-62456")
			expect(report["witnesses"].size).to eq(2)

			show_output, show_status = run_cli("show", "--layer", "original", "--format", "json", "--out", out)
			expect(show_status.exitstatus).to eq(0)
			expect(JSON.parse(show_output)["summary"]["conflict_receipts"]).to eq(["R4"])
		end
	end

	it "runs the correction layer and exposes the diff through the diff command" do
		with_tmp_out do |out|
			_, status_original = run_cli("run", "--case", FIXTURE_CASE, "--out", out)
			expect(status_original.exitstatus).to eq(0)
			_, status_revision = run_cli("run", "--case", FIXTURE_CASE, "--out", out, "--layer", "revision:CORR-1")
			expect(status_revision.exitstatus).to eq(0)

			diff_output, diff_status = run_cli("diff", "--from", "original", "--to", "revision:CORR-1", "--out", out)
			expect(diff_status.exitstatus).to eq(0)
			diff = JSON.parse(diff_output)
			expect(diff["credential_changes"].first["slot"]).to eq("M2")
			expect(diff["resolved_witness_receipts"]).to eq(["R3"])
		end
	end

	it "lists runs and batches as auditable queries" do
		with_tmp_out do |out|
			run_cli("run", "--case", FIXTURE_CASE, "--out", out)
			runs_output, runs_status = run_cli("runs", "--out", out)
			expect(runs_status.exitstatus).to eq(0)
			expect(runs_output).to include("reconcile")

			batches_output, batches_status = run_cli("batches", "--case", FIXTURE_CASE, "--out", out)
			expect(batches_status.exitstatus).to eq(0)
			expect(batches_output).to include("B-MAIN", "B-DELTA", "B-ORPHAN")
		end
	end

	it "returns exit code 2 for a missing layer report" do
		with_tmp_out do |out|
			_output, status = run_cli("show", "--layer", "revision:CORR-1", "--out", out)
			expect(status.exitstatus).to eq(2)
		end
	end
end
