if Concurrent.on_jruby?

  require 'concurrent/executor/java_executor_service'
  require 'concurrent/executor/task_receipt'

  module Concurrent

    # @!macro thread_pool_executor
    # @!macro thread_pool_options
    # @!visibility private
    class JavaThreadPoolExecutor < JavaExecutorService
      include Concern::Deprecation

      # @!macro thread_pool_executor_constant_default_max_pool_size
      DEFAULT_MAX_POOL_SIZE = java.lang.Integer::MAX_VALUE # 2147483647

      # @!macro thread_pool_executor_constant_default_min_pool_size
      DEFAULT_MIN_POOL_SIZE = 0

      # @!macro thread_pool_executor_constant_default_max_queue_size
      DEFAULT_MAX_QUEUE_SIZE = 0

      # @!macro thread_pool_executor_constant_default_thread_timeout
      DEFAULT_THREAD_IDLETIMEOUT = 60

      # @!macro thread_pool_executor_constant_default_synchronous
      DEFAULT_SYNCHRONOUS = false

      # @!macro thread_pool_executor_attr_reader_max_length
      attr_reader :max_length

      # @!macro thread_pool_executor_attr_reader_max_queue
      attr_reader :max_queue

      # @!macro thread_pool_executor_attr_reader_synchronous
      attr_reader :synchronous

      # @!macro thread_pool_executor_method_initialize
      def initialize(opts = {})
        super(opts)
        synchronize do
          @receipts        = {} # queued receipts mapping to their TrackedJob
          @in_flight       = {} # receipts which started running on a JVM worker
          @forced_shutdown = false
        end
      end

      # @!macro executor_service_method_post
      #
      # Routed through {#submit_with_receipt} so every queue entry is a
      # trackable wrapper. Preserves the historical contract: `true` on
      # acceptance or inline execution, `false` under a dropping `:discard`
      # policy, a raised {RejectedExecutionError} under `:abort`.
      def post(*args, &task)
        receipt = submit_with_receipt(*args, &task)
        raise RejectedExecutionError if receipt.outcome == TaskReceipt::OUTCOME_REJECTED
        receipt.admission != TaskReceipt::ADMISSION_DISCARDED
      end

      # Submit a task and receive a {TaskReceipt} describing how it was
      # admitted and where it eventually ends up. See
      # {RubyThreadPoolExecutor#submit_with_receipt} for the full lifecycle
      # semantics; the two implementations follow the same rules.
      #
      # @!macro executor_service_method_post
      # @return [TaskReceipt] the receipt tracking the submission
      def submit_with_receipt(*args, &task)
        raise ArgumentError.new('no block given') unless block_given?
        receipt = TaskReceipt.new.assign_task(task, args)
        synchronize { receipt.ns_owner!(self) }

        unless running?
          ns_receipt_fallback(receipt)
          return receipt
        end

        # For the non-abort policies decide admission ourselves, mirroring
        # java.util.concurrent.ThreadPoolExecutor, so that a discarded task
        # never reaches the JVM and a caller-runs task executes on this
        # thread with a recognizable admission.
        if @fallback_policy != :abort && !ns_admission_available?
          ns_receipt_fallback(receipt)
          return receipt
        end

        job = TrackedJob.new(self, receipt)
        begin
          @executor.submit(job)
        rescue Java::JavaUtilConcurrent::RejectedExecutionException
          ns_receipt_fallback(receipt)
          return receipt
        end

        if job.ran_on_caller?
          receipt.mark_admission(TaskReceipt::ADMISSION_CALLER_RUNS)
        elsif @executor.getQueue.contains(job)
          receipt.mark_admission(TaskReceipt::ADMISSION_QUEUED)
          synchronize { @receipts[receipt] = job }
        else
          receipt.mark_admission(TaskReceipt::ADMISSION_WORKER)
        end
        receipt
      end

      # Replace a task which is still waiting in the queue. The queued
      # wrapper keeps its exact queue position while its receipt is swapped,
      # so the replacement runs in the same place the old task would have.
      #
      # @param [TaskReceipt] receipt the receipt returned when the current
      #   version was submitted
      # @yield the replacement task
      # @return [TaskReceipt] the receipt tracking the replacement task
      # @raise [TaskAmendmentError] when the amendment cannot be applied
      def amend_queued_task(receipt, *args, &task)
        raise ArgumentError.new('no block given') unless block_given?
        new_receipt = TaskReceipt.new.assign_task(task, args)
        status, old_receipt, accepted_receipt = synchronize { ns_amend(receipt, new_receipt) }
        return accepted_receipt if status == TaskReceipt::Amendment::SUCCESS

        raise TaskAmendmentError.new(status, old_receipt)
      end

      # @!visibility private
      def kill
        synchronize { @forced_shutdown = true }
        # Do not hold the Ruby lock while waiting for the JVM pool: worker
        # threads need to re-enter the lock from TrackedJob#run to settle
        # their receipts, and holding it here would deadlock the termination.
        @executor.shutdownNow
        wait_for_termination
        synchronize do
          @receipts.each_key { |queued| queued.complete(TaskReceipt::OUTCOME_NOT_RUN) }
          @receipts.clear
          @in_flight.each_key { |running| running.complete(TaskReceipt::OUTCOME_INTERRUPTED) }
          @in_flight.clear
        end
        true
      end

      # @!visibility private
      def job_started(job)
        synchronize do
          receipt = job.receipt
          @receipts.delete(receipt)
          @in_flight[receipt] = job
        end
      end

      # @!visibility private
      def job_finished(job)
        synchronize { @in_flight.delete(job.receipt) }
      end

      # @!visibility private
      def forced_shutdown?
        synchronize { @forced_shutdown }
      end

      # @!macro executor_service_method_can_overflow_question
      def can_overflow?
        @max_queue != 0
      end

      # @!macro thread_pool_executor_attr_reader_min_length
      def min_length
        @executor.getCorePoolSize
      end

      # @!macro thread_pool_executor_attr_reader_max_length
      def max_length
        @executor.getMaximumPoolSize
      end

      # @!macro thread_pool_executor_attr_reader_length
      def length
        @executor.getPoolSize
      end

      # @!macro thread_pool_executor_attr_reader_largest_length
      def largest_length
        @executor.getLargestPoolSize
      end

      # @!macro thread_pool_executor_attr_reader_scheduled_task_count
      def scheduled_task_count
        @executor.getTaskCount
      end

      # @!macro thread_pool_executor_attr_reader_completed_task_count
      def completed_task_count
        @executor.getCompletedTaskCount
      end

      # @!macro thread_pool_executor_method_active_count
      def active_count
        @executor.getActiveCount
      end

      # @!macro thread_pool_executor_attr_reader_idletime
      def idletime
        @executor.getKeepAliveTime(java.util.concurrent.TimeUnit::SECONDS)
      end

      # @!macro thread_pool_executor_attr_reader_queue_length
      def queue_length
        @executor.getQueue.size
      end

      # @!macro thread_pool_executor_attr_reader_remaining_capacity
      def remaining_capacity
        @max_queue == 0 ? -1 : @executor.getQueue.remainingCapacity
      end

      # @!macro executor_service_method_running_question
      def running?
        super && !@executor.isTerminating
      end

      # @!macro thread_pool_executor_method_prune_pool
      def prune_pool
        deprecated "#prune_pool has no effect and will be removed in the next release."
      end

      private

      def ns_initialize(opts)
        min_length       = opts.fetch(:min_threads, DEFAULT_MIN_POOL_SIZE).to_i
        max_length       = opts.fetch(:max_threads, DEFAULT_MAX_POOL_SIZE).to_i
        idletime         = opts.fetch(:idletime, DEFAULT_THREAD_IDLETIMEOUT).to_i
        @max_queue       = opts.fetch(:max_queue, DEFAULT_MAX_QUEUE_SIZE).to_i
        @synchronous     = opts.fetch(:synchronous, DEFAULT_SYNCHRONOUS)
        @fallback_policy = opts.fetch(:fallback_policy, :abort)

        raise ArgumentError.new("`synchronous` cannot be set unless `max_queue` is 0") if @synchronous && @max_queue > 0
        raise ArgumentError.new("`max_threads` cannot be less than #{DEFAULT_MIN_POOL_SIZE}") if max_length < DEFAULT_MIN_POOL_SIZE
        raise ArgumentError.new("`max_threads` cannot be greater than #{DEFAULT_MAX_POOL_SIZE}") if max_length > DEFAULT_MAX_POOL_SIZE
        raise ArgumentError.new("`min_threads` cannot be less than #{DEFAULT_MIN_POOL_SIZE}") if min_length < DEFAULT_MIN_POOL_SIZE
        raise ArgumentError.new("`min_threads` cannot be more than `max_threads`") if min_length > max_length
        raise ArgumentError.new("#{fallback_policy} is not a valid fallback policy") unless FALLBACK_POLICY_CLASSES.include?(@fallback_policy)

        if @max_queue == 0
          if @synchronous
            queue = java.util.concurrent.SynchronousQueue.new
          else
            queue = java.util.concurrent.LinkedBlockingQueue.new
          end
        else
          queue = java.util.concurrent.LinkedBlockingQueue.new(@max_queue)
        end

        @executor = java.util.concurrent.ThreadPoolExecutor.new(
            min_length,
            max_length,
            idletime,
            java.util.concurrent.TimeUnit::SECONDS,
            queue,
            DaemonThreadFactory.new(ns_auto_terminate?),
            FALLBACK_POLICY_CLASSES[@fallback_policy].new)

      end

      # Whether a new submission can be admitted without triggering the
      # fallback policy, following java.util.concurrent.ThreadPoolExecutor:
      # a worker is created while under the pool size, otherwise a queue slot
      # must be free.
      #
      # @!visibility private
      def ns_admission_available?
        return true if @executor.getPoolSize < @executor.getMaximumPoolSize
        @executor.getQueue.remainingCapacity > 0
      end

      # Settle a receipt which was not admitted to the JVM executor, either
      # because submission was rejected or the pool was no longer running.
      # Rejected and discarded receipts return to the caller; the historical
      # `#post` raise is re-raised by `#post`. A `:caller_runs` receipt always
      # executes inline on the calling thread.
      #
      # @!visibility private
      def ns_receipt_fallback(receipt)
        case @fallback_policy
        when :abort
          receipt.mark_admission(TaskReceipt::ADMISSION_REJECTED)
          receipt.complete(TaskReceipt::OUTCOME_REJECTED)
        when :discard
          receipt.mark_admission(TaskReceipt::ADMISSION_DISCARDED)
          receipt.complete(TaskReceipt::OUTCOME_DISCARDED)
        when :caller_runs
          receipt.mark_admission(TaskReceipt::ADMISSION_CALLER_RUNS)
          begin
            receipt.ns_task.call(*receipt.ns_args)
            receipt.complete(TaskReceipt::OUTCOME_COMPLETED)
          rescue => ex
            log(Concern::Logging::DEBUG, ex)
            receipt.complete(TaskReceipt::OUTCOME_FAILED, ex)
          end
        else
          raise "Unknown fallback policy #{@fallback_policy}"
        end
        receipt
      end

      # @!visibility private
      def ns_amend(old_receipt, new_receipt)
        if old_receipt.nil? || old_receipt.ns_owner != self
          return [TaskReceipt::Amendment::UNKNOWN, old_receipt, nil]
        end

        if @forced_shutdown
          return [TaskReceipt::Amendment::SHUTDOWN, old_receipt, nil]
        end

        job = @receipts[old_receipt]
        unless job
          outcome = old_receipt.ns_outcome
          status =
            if outcome == TaskReceipt::OUTCOME_REPLACED
              TaskReceipt::Amendment::STALE
            elsif outcome == TaskReceipt::OUTCOME_NOT_RUN || outcome == TaskReceipt::OUTCOME_INTERRUPTED
              TaskReceipt::Amendment::SHUTDOWN
            else
              TaskReceipt::Amendment::TAKEN
            end
          return [status, old_receipt, nil]
        end

        unless @executor.getQueue.contains(job)
          return [TaskReceipt::Amendment::TAKEN, old_receipt, nil]
        end

        new_receipt.ns_owner!(self)
        new_receipt.ns_mark_admission!(TaskReceipt::ADMISSION_QUEUED)
        job.receipt = new_receipt
        @receipts.delete(old_receipt)
        @receipts[new_receipt] = job
        old_receipt.ns_complete!(TaskReceipt::OUTCOME_REPLACED, nil, new_receipt)
        [TaskReceipt::Amendment::SUCCESS, old_receipt, new_receipt]
      end

      # Runnable wrapper which stays in the JVM queue at a fixed position
      # while its receipt can be swapped by an amendment.
      #
      # @!visibility private
      class TrackedJob
        include Runnable

        attr_accessor :receipt

        def initialize(pool, receipt)
          @pool       = pool
          @receipt    = receipt
          @submitter  = Thread.current
          @ran_on_caller = false
        end

        # @return [Boolean] whether the JVM caller-runs policy executed this
        #   job on the submitting thread
        def ran_on_caller?
          @ran_on_caller
        end

        def run
          @ran_on_caller = Thread.current == @submitter
          @pool.job_started(self)
          begin
            @receipt.ns_task.call(*@receipt.ns_args)
            @receipt.complete(TaskReceipt::OUTCOME_COMPLETED)
          rescue Exception => ex
            # A forced kill interrupts running JVM worker threads; surface that
            # as an interrupted receipt rather than a business failure.
            outcome = @pool.forced_shutdown? ? TaskReceipt::OUTCOME_INTERRUPTED : TaskReceipt::OUTCOME_FAILED
            @pool.log(Concern::Logging::DEBUG, ex)
            @receipt.complete(outcome, ex)
          ensure
            @pool.job_finished(self)
          end
        end
      end
      private_constant :TrackedJob
    end

  end
end
