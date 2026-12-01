# frozen_string_literal: true

class BatchLoader
  class Executor
    NAMESPACE = :batch_loader

    def self.ensure_current
      Thread.current[NAMESPACE] ||= new
    end

    def self.current
      Thread.current[NAMESPACE]
    end

    def self.clear_current
      Thread.current[NAMESPACE] = nil
    end

    attr_reader :items_by_block, :loaded_values_by_block,
                :trace_requests_by_reader, :trace_results_by_reader

    def initialize
      @items_by_block = Hash.new { |hash, key| hash[key] = Set.new }
      @loaded_values_by_block = Hash.new { |hash, key| hash[key] = {} }
      @trace_requests_by_reader = Hash.new { |hash, key| hash[key] = Set.new }
      @trace_results_by_reader = Hash.new { |hash, key| hash[key] = {} }
    end

    def trace_requests
      trace_requests_by_reader
    end

    def trace_results
      trace_results_by_reader
    end
  end
end
