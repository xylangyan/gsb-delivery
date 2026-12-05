$LOAD_PATH.unshift File.expand_path('../../lib', __FILE__)
require 'aasm'
require 'aasm/workflow'
require_relative 'workflow_test'

module WorkflowAssertions
  def assert_equal(expected, actual, message = nil)
    assert(expected == actual, message || "expected #{expected.inspect}, got #{actual.inspect}")
  end

  def assert_includes(collection, value, message = nil)
    assert(collection.include?(value), message || "expected #{collection.inspect} to include #{value.inspect}")
  end

  def assert_match(pattern, value, message = nil)
    assert(value.match?(pattern), message || "expected #{value.inspect} to match #{pattern.inspect}")
  end

  def flunk(message = 'flunked')
    raise message
  end
end

tests = WorkflowPlanTest.public_instance_methods(false).grep(/^test_/).sort
failures = 0
tests.each do |name|
  instance = WorkflowPlanTest.new
  instance.setup
  begin
    instance.public_send(name)
    puts "ok   #{name}"
  rescue => error
    failures += 1
    puts "FAIL #{name}: #{error.class}: #{error.message}"
    puts error.backtrace.first(6).map { |line| "     #{line}" }.join("\n")
  end
end
puts "#{tests.length} tests, #{failures} failures"
exit(failures.zero? ? 0 : 1)
