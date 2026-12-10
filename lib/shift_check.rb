# frozen_string_literal: true

lib_dir = File.expand_path(__dir__)
$LOAD_PATH.unshift(lib_dir) unless $LOAD_PATH.include?(lib_dir)

module ShiftCheck
	VERSION = "0.1.0"

	class Error < StandardError; end
	class CaseError < Error; end
	class ReplayError < Error; end
end

require_relative "shift_check/canonical"
require_relative "shift_check/support"
require_relative "shift_check/case"
require_relative "shift_check/replay"
require_relative "shift_check/reconciler"
require_relative "shift_check/store"
require_relative "shift_check/runner"
require_relative "shift_check/cli"
