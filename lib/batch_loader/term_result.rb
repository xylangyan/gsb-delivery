# frozen_string_literal: true

class BatchLoader
  class TermResult
    attr_reader :status, :value, :error, :depends_on, :attempt

    def initialize(status:, value: nil, error: nil, depends_on: [], attempt: 1)
      @status = status
      @value = value
      @error = error
      @depends_on = depends_on
      @attempt = attempt
      freeze
    end

    def self.from_term(term)
      new(
        status: term.status,
        value: term.value,
        error: term.error,
        depends_on: term.depends_on.map { |dependency| dependency.key },
        attempt: term.attempt
      )
    end

    def delivered?
      @status == :delivered
    end

    def missing?
      @status == :missing
    end

    def failed?
      @status == :failed
    end

    def effective?
      delivered? || missing?
    end

    def ==(other)
      other.is_a?(self.class) &&
        status == other.status &&
        value == other.value &&
        error == other.error &&
        depends_on == other.depends_on &&
        attempt == other.attempt
    end
    alias eql? ==

    def hash
      [self.class, status, value, error, depends_on, attempt].hash
    end

    def inspect
      "#<BatchLoader::TermResult status=#{status.inspect} value=#{value.inspect} error=#{error.inspect} " \
        "depends_on=#{depends_on.inspect} attempt=#{attempt}>"
    end
  end
end
