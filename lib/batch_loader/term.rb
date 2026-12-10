# frozen_string_literal: true

class BatchLoader
  class Term
    class InvalidTransition < StandardError; end

    attr_reader :block_key, :item, :batch_key, :key, :status, :value, :error, :depends_on, :dependency_specs, :attempt

    def initialize(block_key, item, batch_key:)
      @block_key = block_key
      @item = item
      @batch_key = batch_key
      @key = [batch_key, item]
      @status = :pending
      @value = nil
      @error = nil
      @depends_on = []
      @dependency_specs = []
      @attempt = 1
      @committed = false
    end

    def mark_delivered!(value)
      transition!
      @status = :delivered
      @value = value
      self
    end

    def mark_missing!
      transition!
      @status = :missing
      self
    end

    def mark_failed!(error, depends_on: nil)
      transition!
      @status = :failed
      @error = error
      @depends_on = (depends_on || @depends_on).uniq
      self
    end

    def mark_committed!
      @committed = true
      self
    end

    def reopen!
      raise InvalidTransition, "only failed terms can be reopened, got #{@status}" unless failed?

      @status = :pending
      @error = nil
      @depends_on = []
      @attempt += 1
      self
    end

    def add_dependency!(term)
      return self if term == self || @depends_on.include?(term)

      @depends_on << term
      self
    end

    def add_dependency_spec!(spec)
      @dependency_specs << spec unless @dependency_specs.include?(spec)
      self
    end

    def pending?
      @status == :pending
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

    def resolved?
      delivered? || missing?
    end

    def committed?
      @committed
    end

    def effective_value
      delivered? ? @value : nil
    end

    private

    def transition!
      raise InvalidTransition, "term #{@key.inspect} is already #{@status}" unless pending?
    end
  end
end
