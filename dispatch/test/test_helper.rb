# frozen_string_literal: true

# Self-contained test harness for the dispatch desk. It only needs the
# .gsb bundle (minitest, zip_kit path gem, rubyzip):
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/run_tests.rb

REPO_LIB = File.expand_path("../../lib", __dir__)
DISPATCH_LIB = File.expand_path("../lib", __dir__)

$LOAD_PATH.unshift(REPO_LIB)
$LOAD_PATH.unshift(DISPATCH_LIB)

require "minitest/autorun"
require "zip_kit"
require "zip"
require "dispatch"

module DispatchTestHelpers
  FIXTURE_DIR = File.expand_path("../work_orders", __dir__)
  OUTPUT_DIR = File.expand_path("../output", __dir__)

  def load_fixture(name)
    Dispatch::WorkOrder.load_json(File.join(FIXTURE_DIR, name))
  end

  def temp_zip_path(name)
    dir = Dir.mktmpdir("dispatch-test-")
    path = File.join(dir, name)
    [path, dir]
  end
end

class Minitest::Test
  include DispatchTestHelpers
end
