# frozen_string_literal: true

# Minimal dependency-free test runner (no rspec/minitest available offline).
module RollfillTest
  class Case
    attr_reader :failures

    def initialize
      @failures = []
    end

    def assert(condition, message)
      @failures << message unless condition
    end

    def assert_equal(expected, actual, message = nil)
      return if expected == actual

      @failures << "#{message || 'assert_equal'}: expected #{expected.inspect}, " \
                   "got #{actual.inspect}"
    end

    def assert_nil(actual, message = nil)
      assert(actual.nil?, "#{message || 'assert_nil'}: got #{actual.inspect}")
    end

    def refute_nil(actual, message = nil)
      assert(!actual.nil?, message || 'refute_nil')
    end

    def assert_raises(klass, message = nil)
      yield
      @failures << "#{message || 'assert_raises'}: expected #{klass}, nothing raised"
    rescue StandardError => error
      assert(error.is_a?(klass),
        "#{message || 'assert_raises'}: expected #{klass}, got #{error.class}")
    end
  end

  @groups = []

  def self.group(name, &block)
    @groups << [name, block]
  end

  def self.run
    total_failures = 0
    @groups.each do |name, block|
      test_case = Case.new
      begin
        block.call(test_case)
      rescue StandardError => error
        test_case.failures << "uncaught #{error.class}: #{error.message}"
      end
      if test_case.failures.empty?
        puts "  PASS #{name}"
      else
        total_failures += test_case.failures.size
        puts "  FAIL #{name}"
        test_case.failures.each { |failure| puts "       - #{failure}" }
      end
    end
    puts
    if total_failures.zero?
      puts "all rollfill tests passed"
      true
    else
      puts "#{total_failures} failure(s)"
      false
    end
  end
end
