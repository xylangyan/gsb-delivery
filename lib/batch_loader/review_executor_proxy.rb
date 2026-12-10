# frozen_string_literal: true

require_relative "./executor_proxy"

class BatchLoader
  class ReviewExecutorProxy < ExecutorProxy
    attr_accessor :review, :group_key

    def initialize(default_value, key, review:, group_key:, &block)
      super(default_value, key, executor: review.executor, &block)
      @review = review
      @group_key = group_key
    end

    def global_executor
      @review.executor
    end

    def batch_key
      @block_hash_key
    end

    def before_batch!(items)
      @review.track_fetch!(@block_hash_key, items)
      items.each do |item|
        @review.term_for!(@block_hash_key, item, group_key: @group_key)
      end
    end

    def after_batch!(items, error: nil)
      if error
        items.each { |item| @review.record_failure!(@block_hash_key, item, error) }
        return
      end

      items.each do |item|
        term = @review.term(@block_hash_key, item)
        next unless term&.pending?

        if value_loaded?(item: item)
          term.mark_delivered!(loaded_value(item: item))
        else
          term.mark_missing!
        end
      end
    end
  end
end
