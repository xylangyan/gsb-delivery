require 'concurrent/synchronization/lockable_object'

module Concurrent

  # A receipt handed back by {ThreadPoolExecutor#submit_with_receipt}.
  #
  # A receipt tracks a single task submission from the moment it is accepted
  # until its fate is known. It records how the submission was admitted
  # ({#admission}), where it eventually ended up ({#outcome}), the exception
  # raised by a task that actually ran ({#reason}), and the receipt which
  # replaced it when a queued task was amended ({#replacement}).
  #
  # All readers are safe to call from any thread. A receipt is not reusable:
  # once it has reached a terminal outcome it never changes again.
  #
  # @!macro task_receipt_public_api
  class TaskReceipt < Synchronization::LockableObject

    # The task was handed directly to a pool worker thread.
    ADMISSION_WORKER = :worker

    # The task was placed in the pool's waiting queue.
    ADMISSION_QUEUED = :queued

    # The task ran inline on the submitting thread because the configured
    # `:caller_runs` fallback policy kicked in.
    ADMISSION_CALLER_RUNS = :caller_runs

    # The task was silently discarded by the `:discard` fallback policy.
    ADMISSION_DISCARDED = :discarded

    # The task was rejected by the `:abort` fallback policy.
    ADMISSION_REJECTED = :rejected

    ADMISSIONS = [
      ADMISSION_WORKER,
      ADMISSION_QUEUED,
      ADMISSION_CALLER_RUNS,
      ADMISSION_DISCARDED,
      ADMISSION_REJECTED
    ].freeze

    # The task was executed by a pool worker and completed without error.
    OUTCOME_COMPLETED = :completed

    # The task was executed (by a worker or the caller thread) and raised an
    # error. The error is available through {#reason}.
    OUTCOME_FAILED = :failed

    # The task had started executing on a worker when the pool was forcibly
    # killed (`#kill`), so it never reached a normal completion. It is
    # distinct from {OUTCOME_NOT_RUN} because work did begin.
    OUTCOME_INTERRUPTED = :interrupted

    # The task was accepted into the waiting queue but was dismissed before
    # it could start, for example by {ThreadPoolExecutor#kill}.
    OUTCOME_NOT_RUN = :not_run

    # The task was discarded by the `:discard` fallback policy and never ran.
    OUTCOME_DISCARDED = :discarded

    # The task was rejected by the `:abort` fallback policy and never ran.
    OUTCOME_REJECTED = :rejected

    # The task was amended while still waiting in the queue. It was replaced
    # in the same queue position by another task; the replacing receipt is
    # available through {#replacement}.
    OUTCOME_REPLACED = :replaced

    OUTCOMES = [
      OUTCOME_COMPLETED,
      OUTCOME_FAILED,
      OUTCOME_INTERRUPTED,
      OUTCOME_NOT_RUN,
      OUTCOME_DISCARDED,
      OUTCOME_REJECTED,
      OUTCOME_REPLACED
    ].freeze

    # Terminal statuses of an amendment request, returned by
    # {ThreadPoolExecutor#amend_queued_task} or exposed through
    # {TaskAmendmentError#status}.
    module Amendment
      # The queued task was replaced in its queue position.
      SUCCESS = :success

      # The receipt has already been superseded by an earlier amendment.
      STALE = :stale

      # The task has already been taken by a worker and is running or done.
      TAKEN = :taken

      # The pool has begun a forced (`#kill`) or orderly (`#shutdown`)
      # shutdown and no longer accepts amendments.
      SHUTDOWN = :shutdown

      # The receipt is unknown to the pool, for example because it was
      # produced by a different executor.
      UNKNOWN = :unknown
    end

    def initialize
      super
      synchronize { ns_initialize }
    end

    # @return [Symbol, nil] how the submission was admitted, one of the
    #   `ADMISSION_*` constants, or `nil` until the submission has been
    #   admitted.
    def admission
      synchronize { @admission }
    end

    # @return [Symbol, nil] the terminal outcome of the submission, one of
    #   the `OUTCOME_*` constants, or `nil` while it is still pending.
    def outcome
      synchronize { @outcome }
    end

    # @return [Exception, nil] the error raised by a task which actually
    #   ran, or `nil` when the task did not run or did not fail.
    def reason
      synchronize { @reason }
    end

    # @return [TaskReceipt, nil] the receipt which replaced this one in its
    #   queue position after a successful amendment, or `nil`.
    def replacement
      synchronize { @replacement }
    end

    # @return [Boolean] whether the submission has reached a terminal outcome.
    def complete?
      synchronize { !@outcome.nil? }
    end

    # Block until the submission reaches a terminal outcome.
    #
    # @param [Integer, nil] timeout the maximum time in seconds to wait, or
    #   `nil` to wait indefinitely.
    # @return [TaskReceipt] self
    def wait(timeout = nil)
      synchronize { ns_wait_until(timeout) { !@outcome.nil? } }
      self
    end

    def inspect
      synchronize do
        format '#<%s:0x%x admission: %s outcome: %s>',
               self.class.name, object_id, @admission.inspect, @outcome.inspect
      end
    end

    # @!group Internal lifecycle API, only used by the owning executor

    # @!visibility private
    def assign_task(task, args)
      synchronize do
        @task = task
        @args = args
        self
      end
    end

    # @!visibility private
    def mark_admission(admission)
      synchronize { @admission = admission }
    end

    # @!visibility private
    def complete(outcome, reason = nil, replacement = nil)
      synchronize do
        break false unless @outcome.nil?
        @outcome     = outcome
        @reason      = reason
        @replacement = replacement
        ns_broadcast
        true
      end
    end

    # @!visibility private
    def ns_task
      @task
    end

    # @!visibility private
    def ns_args
      @args
    end

    # @!visibility private
    def ns_outcome
      @outcome
    end

    # @!visibility private
    def ns_owner
      @owner
    end

    # @!visibility private
    def ns_owner!(owner)
      @owner = owner
      self
    end

    # Lifecycle writers used by the owning executor while it holds its own
    # lock. The receipt's admission and queue position are owned by the
    # executor, so these deliberately skip the receipt's lock to avoid
    # nesting the executor lock inside the receipt lock.

    # @!visibility private
    def ns_mark_admission!(admission)
      @admission = admission
    end

    # @!visibility private
    def ns_complete!(outcome, reason = nil, replacement = nil)
      return false unless @outcome.nil?
      @outcome     = outcome
      @reason      = reason
      @replacement = replacement
      true
    end

    # @!endgroup

    private

    def ns_initialize
      @admission   = nil
      @outcome     = nil
      @reason      = nil
      @replacement = nil
      @task        = nil
      @args        = nil
    end
  end

  # Raised by {ThreadPoolExecutor#amend_queued_task} when an amendment cannot
  # be applied. {#status} returns one of the {TaskReceipt::Amendment}
  # constants explaining why.
  class TaskAmendmentError < Error
    # @return [Symbol] the reason the amendment failed.
    attr_reader :status

    # @return [TaskReceipt, nil] the receipt which rejected the amendment.
    attr_reader :receipt

    def initialize(status, receipt = nil)
      @status  = status
      @receipt = receipt
      super "task amendment failed: #{status}"
    end
  end
end
