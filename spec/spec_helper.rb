# frozen_string_literal: true

require "rspec"
require "fileutils"
require "tmpdir"
require "stringio"

ROOT_DIR = File.expand_path("..", __dir__)
LIB_DIR = File.join(ROOT_DIR, "lib")
FIXTURE_CASE = File.join(ROOT_DIR, "examples", "handover-case")
BIN_PATH = File.join(ROOT_DIR, "bin", "shift-check")

$LOAD_PATH.unshift(LIB_DIR) unless $LOAD_PATH.include?(LIB_DIR)

require "shift_check"

RSpec.configure do |config|
	config.expect_with :rspec do |expectations|
		expectations.syntax = :expect
	end
end

def with_tmp_out
	dir = Dir.mktmpdir("shift-check-spec-")
	yield dir
ensure
	FileUtils.rm_rf(dir)
end

def conclusion_signature(report)
	{
		"formal" => report["formal_rows"].map do |row|
			{"receipt" => row["receipt"], "values" => row["completed_values"],
			 "choices" => row["choices"].map { |choice| [choice["slot"], choice["choice"]["key"]] }}
		end,
		"decisions" => report["credential_decisions"].map { |decision| [decision["slot"], decision["choice_key"]] },
		"witnesses" => report["witnesses"].map do |witness|
			{"assignment" => witness["complete_assignment"],
			 "r3" => witness["completed_receipts"]["R3"]}
		end,
		"conflicts" => report["conflicts"].map do |conflict|
			{"receipt" => conflict["receipt"], "dead_end_seq" => conflict["dead_end"]["seq"],
			 "reason" => conflict["dead_end"]["reason"]}
		end
	}
end
