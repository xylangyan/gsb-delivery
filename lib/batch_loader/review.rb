# frozen_string_literal: true

require "monitor"
require_relative "./executor"
require_relative "./term"
require_relative "./term_result"

class BatchLoader
  class Review
    class Timeout < StandardError
      attr_reader :review_key, :pending_groups

      def initialize(review_key, pending_groups)
        @review_key = review_key
        @pending_groups = pending_groups
        super("review #{review_key.inspect} timed out waiting for groups #{pending_groups.inspect}")
      end
    end

    class DependencyError < StandardError
      attr_reader :chain

      def initialize(chain)
        @chain = chain
        super("unresolved dependency chain: #{chain.inspect}")
      end
    end

    class UnknownGroup < StandardError; end
    class NotCommitted < StandardError; end

    @registry = {}
    @registry_mutex = Mutex.new

    class << self
      def open(key, groups:)
        review = @registry_mutex.synchronize do
          @registry[key] ||= new(key)
        end
        Array(groups).each { |group_key| review.register_group(group_key) }
        review.bind_current

        if block_given?
          begin
            yield review
          ensure
            review.unbind_current
          end
        else
          review
        end
      end

      def find(key)
        @registry_mutex.synchronize { @registry[key] }
      end

      def find!(key)
        find(key) || raise(KeyError, "unknown review #{key.inspect}")
      end

      def current
        key = Thread.current[:batch_loader_current_review_key]
        key && find(key)
      end

      def clear_registry!
        @registry_mutex.synchronize { @registry.clear }
        Thread.current[:batch_loader_current_review_key] = nil
      end

      def delete(key)
        review = @registry_mutex.synchronize { @registry.delete(key) }
        review&.unbind_current
        review
      end

      def registry_size
        @registry_mutex.synchronize { @registry.size }
      end
    end

    attr_reader :key, :groups, :terms_by_key, :attempt, :fetches

    def initialize(key)
      @key = key
      @groups = {}
      @terms_by_key = {}
      @snapshot = {}
      @attempt = 1
      @fetches = []
      @committed = false
      @failed = false
      @monitor = Monitor.new
      @condition = @monitor.new_cond
      rebuild_executor
    end

    def bind_current
      Thread.current[:batch_loader_current_review_key] = @key
      self
    end

    def activate
      previous = Thread.current[:batch_loader_current_review_key]
      bind_current
      yield self
    ensure
      Thread.current[:batch_loader_current_review_key] = previous
    end

    def unbind_current
      if Thread.current[:batch_loader_current_review_key] == @key
        Thread.current[:batch_loader_current_review_key] = nil
      end
      self
    end

    def close!
      unbind_current
      self.class.delete(@key)
      self
    end

    def register_group(group_key)
      synchronize do
        @groups[group_key] ||= {terms: []}
        @condition.broadcast
      end
      self
    end

    def group_keys
      synchronize { @groups.keys.dup }
    end

    def term_for!(batch_key, item, group_key:, depends_on: nil)
      synchronize do
        unless @groups.key?(group_key)
          raise UnknownGroup, "group #{group_key.inspect} is not part of review #{@key.inspect}"
        end

        term = find_or_build_term(batch_key, item)
        group = @groups[group_key]
        group[:terms] << term unless group[:terms].include?(term)

        normalize_specs(depends_on).each do |spec|
          term.add_dependency_spec!(spec)
          link_dependency(term, spec)
        end

        @condition.broadcast
        term
      end
    end

    def declare_dependency!(batch_key:, item:, dependency_group:, dependency_item:)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        return unless term

        spec = {group: dependency_group, item: dependency_item}
        term.add_dependency_spec!(spec)
        link_dependency(term, spec)
        @condition.broadcast
        term
      end
    end

    def record_explicit!(batch_key, item, value)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        if term&.pending?
          term.mark_delivered!(value)
          @condition.broadcast
        end
        term
      end
    end

    def record_missing!(batch_key, item)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        if term&.pending?
          term.mark_missing!
          @condition.broadcast
        end
        term
      end
    end

    def record_failure!(batch_key, item, error)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        if term && !term.resolved?
          term.mark_failed!(error, depends_on: dependency_chain(term))
          @failed = true
          @condition.broadcast
        end
        term
      end
    end

    def track_fetch!(batch_key, items)
      synchronize do
        @fetches << {attempt: @attempt, batch_key: batch_key, items: items.dup, at: Time.now.to_f}
        @fetches.size
      end
    end

    def fetch_count(batch_key = nil)
      synchronize do
        entries = batch_key ? @fetches.select { |fetch| fetch[:batch_key] == batch_key } : @fetches
        entries.size
      end
    end

    def fetches_for_attempt(attempt_number = @attempt)
      synchronize { @fetches.select { |fetch| fetch[:attempt] == attempt_number } }
    end

    def executor
      @executor
    end

    def active?
      !@committed
    end

    def committed?
      synchronize { @committed }
    end

    def failed?
      synchronize { @failed }
    end

    def terms_for_group(group_key)
      synchronize do
        group = @groups[group_key]
        raise UnknownGroup, "unknown group #{group_key.inspect}" unless group

        group[:terms].dup
      end
    end

    def group_settled?(group_key)
      synchronize do
        group = @groups[group_key]
        group && group[:terms].none?(&:pending?)
      end
    end

    def group_effective?(group_key)
      synchronize do
        group = @groups[group_key]
        @committed && group && group[:terms].any? && group[:terms].all?(&:resolved?)
      end
    end

    def all_groups_settled?
      synchronize do
        @groups.keys.any? &&
          @groups.values.all? { |group| group[:terms].none?(&:pending?) }
      end
    end

    def ready_to_commit?
      synchronize do
        terms = @terms_by_key.values
        @groups.keys.any? && terms.any? && terms.none?(&:failed?) && terms.all?(&:resolved?)
      end
    end

    def all_effective?
      synchronize { @committed && ready_to_commit? }
    end

    def wait_for_settlement(timeout: nil)
      synchronize do
        deadline = timeout ? Time.now.to_f + timeout : nil
        until all_groups_settled?
          remaining = deadline ? deadline - Time.now.to_f : nil
          if remaining && remaining <= 0
            pending = @groups.reject { |_, group| group[:terms].none?(&:pending?) }.keys
            raise Review::Timeout.new(@key, pending)
          end

          @condition.wait(remaining)
        end
      end
      self
    end

    def commit!(timeout: nil)
      wait_for_settlement(timeout: timeout)

      synchronize do
        finalize_dependent_terms!

        if @terms_by_key.values.any?(&:failed?)
          @failed = true
          @committed = false
          return false
        end

        @terms_by_key.each_value do |term|
          next unless term.resolved?

          @snapshot[term.key] = {status: term.status, value: term.value, attempt: term.attempt}
          term.mark_committed!
        end
        @committed = true
        @failed = false
        @condition.broadcast
        true
      end
    end

    def fail!(error)
      synchronize do
        @terms_by_key.each_value do |term|
          next unless term.pending?

          term.mark_failed!(error, depends_on: dependency_chain(term))
        end
        @failed = true
        @condition.broadcast
      end
      self
    end

    def reopen!
      synchronize do
        raise NotCommitted, "committed reviews cannot be reopened" if @committed

        reopened = @terms_by_key.values.select do |term|
          next false unless term.failed?

          term.reopen!
          @executor.unload_value(term.batch_key, term.item)
          @executor.readd_item(term.batch_key, term.item)
          true
        end
        @failed = false
        @attempt += 1
        @condition.broadcast
        reopened
      end
    end

    def term(batch_key, item)
      synchronize { @terms_by_key[[batch_key, item]] }
    end

    def term_result(batch_key, item)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        return TermResult.new(status: :missing, attempt: @attempt) unless term

        TermResult.from_term(term)
      end
    end

    def results(group_key: nil)
      synchronize do
        terms = group_key ? terms_for_group(group_key) : @terms_by_key.values
        terms.each_with_object({}) do |term, memo|
          memo[term.item] = TermResult.from_term(term)
        end
      end
    end

    def committed_value(batch_key, item)
      synchronize do
        entry = @snapshot[[batch_key, item]]
        entry ? entry[:value] : nil
      end
    end

    def has_committed_value?(batch_key, item)
      synchronize { @snapshot.key?([batch_key, item]) }
    end

    def dependency_chain(term)
      seen = {}
      collect_chain(term, seen)
      seen.values
    end

    def dependency_chain_for(batch_key, item)
      synchronize do
        term = @terms_by_key[[batch_key, item]]
        return [] unless term

        dependency_chain(term).map(&:key)
      end
    end

    private

    def synchronize(&block)
      @monitor.synchronize(&block)
    end

    def rebuild_executor
      @executor = Executor.new
    end

    def find_or_build_term(batch_key, item)
      @terms_by_key[[batch_key, item]] ||= Term.new(batch_key, item, batch_key: batch_key)
    end

    def normalize_specs(specs)
      case specs
      when nil then []
      when Hash then [specs]
      else specs.to_a
      end
    end

    def link_dependency(term, spec)
      group = @groups[spec[:group]]
      return unless group

      dependency = group[:terms].find { |candidate| candidate.item == spec[:item] }
      term.add_dependency!(dependency) if dependency
    end

    def finalize_dependent_terms!
      @terms_by_key.values.each do |term|
        next unless term.pending?

        blocking = dependency_chain(term).select { |dependency| dependency.failed? || dependency.missing? }
        next if blocking.empty?

        term.mark_failed!(
          DependencyError.new(blocking.map(&:key)),
          depends_on: dependency_chain(term)
        )
      end
    end

    def collect_chain(term, seen)
      return if seen.key?(term.key)

      seen[term.key] = term
      term.dependency_specs.each { |spec| link_dependency(term, spec) }
      term.depends_on.each { |dependency| collect_chain(dependency, seen) }
    end
  end
end
