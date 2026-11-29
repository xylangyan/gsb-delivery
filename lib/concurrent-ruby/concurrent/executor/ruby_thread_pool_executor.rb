require 'thread'
require 'concurrent/atomic/event'
require 'concurrent/concern/logging'
require 'concurrent/executor/ruby_executor_service'
require 'concurrent/executor/task_receipt'
require 'concurrent/utility/monotonic_time'
require 'concurrent/collection/timeout_queue'

module Concurrent

  # @!macro thread_pool_executor
  # @!macro thread_pool_options
  # @!visibility private
  class RubyThreadPoolExecutor < RubyExecutorService
    include Concern::Deprecation

    # @!macro thread_pool_executor_constant_default_max_pool_size
    DEFAULT_MAX_POOL_SIZE      = 2_147_483_647 # java.lang.Integer::MAX_VALUE

    # @!macro thread_pool_executor_constant_default_min_pool_size
    DEFAULT_MIN_POOL_SIZE      = 0

    # @!macro thread_pool_executor_constant_default_max_queue_size
    DEFAULT_MAX_QUEUE_SIZE     = 0

    # @!macro thread_pool_executor_constant_default_thread_timeout
    DEFAULT_THREAD_IDLETIMEOUT = 60

    # @!macro thread_pool_executor_constant_default_synchronous
    DEFAULT_SYNCHRONOUS = false

    # @!macro thread_pool_executor_attr_reader_max_length
    attr_reader :max_length

    # @!macro thread_pool_executor_attr_reader_min_length
    attr_reader :min_length

    # @!macro thread_pool_executor_attr_reader_idletime
    attr_reader :idletime

    # @!macro thread_pool_executor_attr_reader_max_queue
    attr_reader :max_queue

    # @!macro thread_pool_executor_attr_reader_synchronous
    attr_reader :synchronous

    # @!macro thread_pool_executor_method_initialize
    def initialize(opts = {})
      super(opts)
    end

    # @!macro executor_service_method_post
    #
    # Tasks are routed through {#submit_with_receipt} so the waiting queue
    # always holds receipts. The historical contract is preserved: `true`
    # when the task is accepted or run inline, `false` when the `:discard`
    # policy drops it, a raised {RejectedExecutionError} under `:abort`.
    def post(*args, &task)
      receipt = submit_with_receipt(*args, &task)
      raise RejectedExecutionError if receipt.outcome == TaskReceipt::OUTCOME_REJECTED
      receipt.admission != TaskReceipt::ADMISSION_DISCARDED
    end

    # Submit a task and receive a {TaskReceipt} describing what the pool did
    # with it and where it eventually ends up.
    #
    # The returned receipt is always terminal once the submission is settled:
    # a queued or worker-admitted task ends as `:completed`, `:failed`,
    # `:interrupted` (killed after it started), `:not_run` (dismissed by
    # `#kill` before it started) or `:replaced`; a fallback admission ends
    # as `:discarded` or `:rejected`. A `:caller_runs` admission executes
    # inline before this method returns and ends as `:completed` or
    # `:failed`.
    #
    # @!macro executor_service_method_post
    # @return [TaskReceipt] the receipt tracking the submission
    def submit_with_receipt(*args, &task)
      raise ArgumentError.new('no block given') unless block_given?
      receipt = TaskReceipt.new.assign_task(task, args)
      deferred_action = synchronize do
        receipt.ns_owner!(self)
        if ns_running?
          ns_execute_with_receipt(receipt)
        else
          ns_fallback_with_receipt(receipt)
        end
      end
      if deferred_action
        deferred_action.call
      else
        receipt
      end
    end

    # Replace a task which is still waiting in the queue.
    #
    # The new task takes over the exact queue position of the old one. On
    # success the old receipt terminates with outcome `:replaced` and exposes
    # the new receipt through {TaskReceipt#replacement}, while the returned
    # new receipt is admitted as `:queued` and continues the normal
    # lifecycle. An orderly `#shutdown` does not prevent an amendment as long
    # as the task still occupies a queue position; a forced `#kill` does.
    #
    # @param [TaskReceipt] receipt the receipt returned when the current
    #   version was submitted
    # @yield the replacement task
    # @return [TaskReceipt] the receipt tracking the replacement task
    # @raise [TaskAmendmentError] when the amendment cannot be applied; the
    #   error's `#status` is one of the {TaskReceipt::Amendment} constants
    #   (`:stale`, `:taken`, `:shutdown` or `:unknown`) and `#receipt` is the
    #   receipt which rejected the amendment
    def amend_queued_task(receipt, *args, &task)
      raise ArgumentError.new('no block given') unless block_given?
      new_receipt = TaskReceipt.new.assign_task(task, args)
      status, old_receipt, accepted_receipt = synchronize { ns_amend(receipt, new_receipt) }
      return accepted_receipt if status == TaskReceipt::Amendment::SUCCESS

      raise TaskAmendmentError.new(status, old_receipt)
    end

    # @!macro thread_pool_executor_attr_reader_largest_length
    def largest_length
      synchronize { @largest_length }
    end

    # @!macro thread_pool_executor_attr_reader_scheduled_task_count
    def scheduled_task_count
      synchronize { @scheduled_task_count }
    end

    # @!macro thread_pool_executor_attr_reader_completed_task_count
    def completed_task_count
      synchronize { @completed_task_count }
    end

    # @!macro thread_pool_executor_method_active_count
    def active_count
      synchronize do
        @pool.length - @ready.length
      end
    end

    # @!macro executor_service_method_can_overflow_question
    def can_overflow?
      synchronize { ns_limited_queue? }
    end

    # @!macro thread_pool_executor_attr_reader_length
    def length
      synchronize { @pool.length }
    end

    # @!macro thread_pool_executor_attr_reader_queue_length
    def queue_length
      synchronize { @queue.length }
    end

    # @!macro thread_pool_executor_attr_reader_remaining_capacity
    def remaining_capacity
      synchronize do
        if ns_limited_queue?
          @max_queue - @queue.length
        else
          -1
        end
      end
    end

    # removes the worker if it can be pruned
    #
    # @return [true, false] if the worker was pruned
    #
    # @!visibility private
    def prune_worker(worker)
      synchronize do
        if ns_prunable_capacity > 0
          remove_worker worker
          true
        else
          false
        end
      end
    end

    # @!visibility private
    def remove_worker(worker)
      synchronize do
        ns_remove_ready_worker worker
        ns_remove_busy_worker worker
      end
    end

    # @!visibility private
    def ready_worker(worker, last_message)
      synchronize { ns_ready_worker worker, last_message }
    end

    # @!visibility private
    def worker_died(worker)
      synchronize { ns_worker_died worker }
    end

    # @!visibility private
    def worker_task_completed
      synchronize { @completed_task_count += 1 }
    end

    # Called by a worker after the receipt's task has settled (completed,
    # failed or the worker died while running it).
    #
    # @!visibility private
    def worker_receipt_settled(receipt)
      synchronize { @in_flight.delete(receipt) }
    end

    # @!macro thread_pool_executor_method_prune_pool
    def prune_pool
      deprecated "#prune_pool has no effect and will be removed in next the release, see https://github.com/ruby-concurrency/concurrent-ruby/pull/1082."
    end

    private

    # @!visibility private
    def ns_initialize(opts)
      @min_length      = opts.fetch(:min_threads, DEFAULT_MIN_POOL_SIZE).to_i
      @max_length      = opts.fetch(:max_threads, DEFAULT_MAX_POOL_SIZE).to_i
      @idletime        = opts.fetch(:idletime, DEFAULT_THREAD_IDLETIMEOUT).to_i
      @max_queue       = opts.fetch(:max_queue, DEFAULT_MAX_QUEUE_SIZE).to_i
      @synchronous     = opts.fetch(:synchronous, DEFAULT_SYNCHRONOUS)
      @fallback_policy = opts.fetch(:fallback_policy, :abort)

      raise ArgumentError.new("`synchronous` cannot be set unless `max_queue` is 0") if @synchronous && @max_queue > 0
      raise ArgumentError.new("#{@fallback_policy} is not a valid fallback policy") unless FALLBACK_POLICIES.include?(@fallback_policy)
      raise ArgumentError.new("`max_threads` cannot be less than #{DEFAULT_MIN_POOL_SIZE}") if @max_length < DEFAULT_MIN_POOL_SIZE
      raise ArgumentError.new("`max_threads` cannot be greater than #{DEFAULT_MAX_POOL_SIZE}") if @max_length > DEFAULT_MAX_POOL_SIZE
      raise ArgumentError.new("`min_threads` cannot be less than #{DEFAULT_MIN_POOL_SIZE}") if @min_length < DEFAULT_MIN_POOL_SIZE
      raise ArgumentError.new("`min_threads` cannot be more than `max_threads`") if min_length > max_length

      @pool                 = [] # all workers
      @ready                = [] # used as a stash (most idle worker is at the start)
      @queue                = [] # used as queue, holds TaskReceipt instances
      # @ready or @queue is empty at all times
      @receipts             = {} # receipts currently occupying a queue position
      @in_flight            = {} # receipts handed to a worker but not settled
      @forced_shutdown      = false
      @scheduled_task_count = 0
      @completed_task_count = 0
      @largest_length       = 0
      @workers_counter      = 0
      @ruby_pid             = $$ # detects if Ruby has forked
    end

    # @!visibility private
    def ns_limited_queue?
      @max_queue != 0
    end

    # Admit a receipt-bearing submission while the pool lock is held.
    #
    # @return [nil, Proc] nil when the receipt was admitted to a worker or
    #   the queue, otherwise a deferred action applying the fallback policy
    #
    # @!visibility private
    def ns_execute_with_receipt(receipt)
      ns_reset_if_forked

      if ns_assign_receipt_to_worker(receipt)
        @scheduled_task_count += 1
        receipt.ns_mark_admission!(TaskReceipt::ADMISSION_WORKER)
        nil
      elsif ns_enqueue_receipt(receipt)
        @scheduled_task_count += 1
        receipt.ns_mark_admission!(TaskReceipt::ADMISSION_QUEUED)
        @receipts[receipt] = true
        nil
      else
        ns_fallback_with_receipt(receipt)
      end
    end

    # Build the deferred fallback action for a receipt which could not be
    # admitted to a worker or the queue, or which was submitted while the
    # pool was no longer running. Rejected and discarded receipts are settled
    # immediately (the historical `#post` raise is re-raised by `#post`
    # itself); a `:caller_runs` receipt always executes inline, including
    # after an orderly shutdown has stopped new admissions.
    #
    # @return [nil, Proc] nil when no inline work is needed, otherwise the
    #   deferred caller-runs action
    #
    # @!visibility private
    def ns_fallback_with_receipt(receipt)
      case fallback_policy
      when :abort
        receipt.ns_mark_admission!(TaskReceipt::ADMISSION_REJECTED)
        receipt.ns_complete!(TaskReceipt::OUTCOME_REJECTED)
        nil
      when :discard
        receipt.ns_mark_admission!(TaskReceipt::ADMISSION_DISCARDED)
        receipt.ns_complete!(TaskReceipt::OUTCOME_DISCARDED)
        nil
      when :caller_runs
        receipt.ns_mark_admission!(TaskReceipt::ADMISSION_CALLER_RUNS)
        lambda { ns_run_receipt_on_caller(receipt) }
      else
        lambda { fail "Unknown fallback policy #{fallback_policy}" }
      end
    end

    # Run a caller-runs receipt inline and settle it with its real outcome.
    #
    # @!visibility private
    def ns_run_receipt_on_caller(receipt)
      begin
        receipt.ns_task.call(*receipt.ns_args)
        receipt.complete(TaskReceipt::OUTCOME_COMPLETED)
      rescue => ex
        log DEBUG, ex
        receipt.complete(TaskReceipt::OUTCOME_FAILED, ex)
      end
      receipt
    end

    # Apply an amendment while the pool lock is held.
    #
    # An orderly shutdown keeps the queued tasks alive, so amendments remain
    # legal until the position is taken by a worker. A forced kill dismisses
    # the queue immediately and amendments are refused.
    #
    # @return [Array(Symbol, TaskReceipt, TaskReceipt, nil)] the amendment
    #   status, the old receipt and either the new receipt or `nil`
    #
    # @!visibility private
    def ns_amend(old_receipt, new_receipt)
      ns_reset_if_forked

      if old_receipt.nil? || old_receipt.ns_owner != self
        return [TaskReceipt::Amendment::UNKNOWN, old_receipt, nil]
      end

      if @forced_shutdown
        return [TaskReceipt::Amendment::SHUTDOWN, old_receipt, nil]
      end

      unless @receipts.delete(old_receipt)
        # The receipt once occupied a queue position but no longer does.
        outcome = old_receipt.ns_outcome
        status =
          if outcome == TaskReceipt::OUTCOME_REPLACED
            TaskReceipt::Amendment::STALE
          elsif outcome == TaskReceipt::OUTCOME_NOT_RUN
            TaskReceipt::Amendment::SHUTDOWN
          else
            TaskReceipt::Amendment::TAKEN
          end
        return [status, old_receipt, nil]
      end

      index = @queue.index(old_receipt)
      unless index
        # Defensive: a registered receipt must have a live queue position.
        @receipts[old_receipt] = true
        return [TaskReceipt::Amendment::UNKNOWN, old_receipt, nil]
      end

      new_receipt.ns_owner!(self)
      @queue[index] = new_receipt
      @receipts[new_receipt] = true
      new_receipt.ns_mark_admission!(TaskReceipt::ADMISSION_QUEUED)
      old_receipt.ns_complete!(TaskReceipt::OUTCOME_REPLACED, nil, new_receipt)
      [TaskReceipt::Amendment::SUCCESS, old_receipt, new_receipt]
    end

    # @!visibility private
    def ns_shutdown_execution
      ns_reset_if_forked

      if @pool.empty?
        # nothing to do
        stopped_event.set
      end

      if @queue.empty?
        # no more tasks will be accepted, just stop all workers
        @pool.each(&:stop)
      end
    end

    # @!visibility private
    def ns_kill_execution
      # TODO log out unprocessed tasks in queue
      # TODO try to shutdown first?
      @forced_shutdown = true
      @queue.each do |receipt|
        @receipts.delete(receipt)
        receipt.ns_complete!(TaskReceipt::OUTCOME_NOT_RUN)
      end
      @queue.clear
      @in_flight.each_key do |receipt|
        receipt.complete(TaskReceipt::OUTCOME_INTERRUPTED)
      end
      @in_flight.clear
      @pool.each(&:kill)
      @pool.clear
      @ready.clear
    end

    # tries to assign a receipt-bearing task to a worker, trying to get one
    # from @ready or to create a new one
    # @return [true, false] if the task is assigned to a worker
    #
    # @!visibility private
    def ns_assign_receipt_to_worker(receipt)
      # keep growing if the pool is not at the minimum yet
      worker, _ = (@ready.pop if @pool.size >= @min_length) || ns_add_busy_worker
      if worker
        worker << receipt
        @in_flight[receipt] = true
        true
      else
        false
      end
    rescue ThreadError
      # Raised when the operating system refuses to create the new thread
      return false
    end

    # tries to enqueue a receipt-bearing task
    # @return [true, false] if enqueued
    #
    # @!visibility private
    def ns_enqueue_receipt(receipt)
      return false if @synchronous

      if !ns_limited_queue? || @queue.size < @max_queue
        @queue << receipt
        true
      else
        false
      end
    end

    # @!visibility private
    def ns_worker_died(worker)
      ns_remove_busy_worker worker
      replacement_worker = ns_add_busy_worker
      ns_ready_worker replacement_worker, Concurrent.monotonic_time, false if replacement_worker
    end

    # creates new worker which has to receive work to do after it's added
    # @return [nil, Worker] nil of max capacity is reached
    #
    # @!visibility private
    def ns_add_busy_worker
      return if @pool.size >= @max_length

      @workers_counter += 1
      @pool << (worker = Worker.new(self, @workers_counter))
      @largest_length = @pool.length if @pool.length > @largest_length
      worker
    end

    # handle ready worker, giving it new job or assigning back to @ready
    #
    # @!visibility private
    def ns_ready_worker(worker, last_message, success = true)
      receipt = @queue.shift
      if receipt
        @receipts.delete(receipt)
        @in_flight[receipt] = true
        worker << receipt
      else
        # stop workers when !running?, do not return them to @ready
        if running?
          raise unless last_message
          @ready.push([worker, last_message])
        else
          worker.stop
        end
      end
    end

    # removes a worker which is not tracked in @ready
    #
    # @!visibility private
    def ns_remove_busy_worker(worker)
      @pool.delete(worker)
      stopped_event.set if @pool.empty? && !running?
      true
    end

    # @!visibility private
    def ns_remove_ready_worker(worker)
      if index = @ready.index { |rw, _| rw == worker }
        @ready.delete_at(index)
      end
      true
    end

    # @return [Integer] number of excess idle workers which can be removed without
    #                   going below min_length, or all workers if not running
    #
    # @!visibility private
    def ns_prunable_capacity
      if running?
        [@pool.size - @min_length, @ready.size].min
      else
        @pool.size
      end
    end

    # @!visibility private
    def ns_reset_if_forked
      if $$ != @ruby_pid
        @queue.clear
        @receipts.clear
        @in_flight.clear
        @forced_shutdown = false
        @ready.clear
        @pool.clear
        @scheduled_task_count = 0
        @completed_task_count = 0
        @largest_length       = 0
        @workers_counter      = 0
        @ruby_pid             = $$
      end
    end

    # @!visibility private
    class Worker
      include Concern::Logging

      def initialize(pool, id)
        # instance variables accessed only under pool's lock so no need to sync here again
        @queue  = Collection::TimeoutQueue.new
        @pool   = pool
        @thread = create_worker @queue, pool, pool.idletime

        if @thread.respond_to?(:name=)
          @thread.name = [pool.name, 'worker', id].compact.join('-')
        end
      end

      def <<(message)
        @queue << message
      end

      def stop
        @queue << :stop
      end

      def kill
        @thread.kill
      end

      private

      def create_worker(queue, pool, idletime)
        Thread.new(queue, pool, idletime) do |my_queue, my_pool, my_idletime|
          catch(:stop) do
            prunable = true

            loop do
              timeout = prunable && my_pool.running? ? my_idletime : nil
              case message = my_queue.pop(timeout: timeout)
              when nil
                throw :stop if my_pool.prune_worker(self)
                prunable = false
              when :stop
                my_pool.remove_worker(self)
                throw :stop
              else
                run_receipt my_pool, message
                my_pool.ready_worker(self, Concurrent.monotonic_time)
                prunable = true
              end
            end
          end
        end
      end

      def run_receipt(pool, receipt)
        receipt.ns_task.call(*receipt.ns_args)
        receipt.complete(TaskReceipt::OUTCOME_COMPLETED)
        pool.worker_task_completed
      rescue => ex
        # let it fail
        log DEBUG, ex
        receipt.complete(TaskReceipt::OUTCOME_FAILED, ex)
        pool.worker_task_completed
      rescue Exception => ex
        log ERROR, ex
        receipt.complete(TaskReceipt::OUTCOME_FAILED, ex)
        pool.worker_died(self)
        throw :stop
      ensure
        pool.worker_receipt_settled(receipt)
      end
    end

    private_constant :Worker
  end
end
