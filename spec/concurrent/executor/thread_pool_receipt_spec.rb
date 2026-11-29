require 'concurrent/executor/thread_pool_executor'
require 'concurrent/executor/task_receipt'

module Concurrent
  RSpec.describe ThreadPoolExecutor do

    # A tiny stand-in for the crawler: every fetch is recorded in order with
    # its page and include parameter, and can be parked on a gate so a worker
    # stays "stuck" on a given page.
    class FetchLog
      def initialize
        @mutex = Mutex.new
        @calls = []
      end

      def record(page, include_param)
        @mutex.synchronize { @calls << [page, include_param] }
      end

      def calls
        @mutex.synchronize { @calls.dup }
      end

      def calls_for(page)
        calls.select { |p, _| p == page }
      end
    end

    let(:log) { FetchLog.new }

    def fetch_task(page, include_param, gate: nil, started: nil)
      proc do
        started&.set
        gate&.wait
        log.record(page, include_param)
      end
    end

    def single_worker_pool(policy)
      described_class.new(
        min_threads: 1,
        max_threads: 1,
        max_queue: 2,
        fallback_policy: policy
      )
    end

    describe '#submit_with_receipt admission and outcome' do
      it 'runs a free task on a worker and completes it' do
        pool = single_worker_pool(:caller_runs)
        receipt = pool.submit_with_receipt { log.record(1, 'active') }
        receipt.wait(5)

        expect(receipt.admission).to eq TaskReceipt::ADMISSION_WORKER
        expect(receipt.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(receipt.reason).to be_nil
        expect(receipt.complete?).to be true
        expect(log.calls).to eq [[1, 'active']]

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'records a business failure separately from a task that never ran' do
        pool = single_worker_pool(:caller_runs)
        failing = pool.submit_with_receipt { raise 'boom' }
        failing.wait(5)

        expect(failing.admission).to eq TaskReceipt::ADMISSION_WORKER
        expect(failing.outcome).to eq TaskReceipt::OUTCOME_FAILED
        expect(failing.reason).to be_a(RuntimeError).and have_attributes(message: 'boom')

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'marks a discarded task without running it' do
        gate = Event.new
        pool = single_worker_pool(:discard)
        pool.submit_with_receipt { gate.wait }
        pool.submit_with_receipt { log.record(1, 'active') }
        pool.submit_with_receipt { log.record(2, 'active') }
        dropped = pool.submit_with_receipt { log.record(3, 'active') }

        expect(dropped.admission).to eq TaskReceipt::ADMISSION_DISCARDED
        expect(dropped.outcome).to eq TaskReceipt::OUTCOME_DISCARDED
        expect(dropped.complete?).to be true

        gate.set
        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
        expect(log.calls.map(&:first)).to contain_exactly(1, 2)
      end

      it 'returns a rejected receipt while #post keeps raising' do
        gate = Event.new
        pool = single_worker_pool(:abort)
        pool.submit_with_receipt { gate.wait }
        pool.submit_with_receipt { log.record(1, 'active') }
        pool.submit_with_receipt { log.record(2, 'active') }
        rejected = pool.submit_with_receipt { log.record(3, 'active') }

        expect(rejected.admission).to eq TaskReceipt::ADMISSION_REJECTED
        expect(rejected.outcome).to eq TaskReceipt::OUTCOME_REJECTED
        expect(log.calls).to be_empty

        expect { pool.post { log.record(4, 'active') } }.to raise_error(RejectedExecutionError)

        gate.set
        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'runs a caller_runs overflow task inline on the submitting thread' do
        gate = Event.new
        inline_started = Event.new
        executing_thread = Queue.new
        pool = single_worker_pool(:caller_runs)
        pool.submit_with_receipt { gate.wait }
        pool.submit_with_receipt { nil }
        pool.submit_with_receipt { nil }

        submitter = in_thread do
          @inline_receipt = pool.submit_with_receipt do
            executing_thread << Thread.current
            inline_started.set
            gate.wait
            log.record(43, 'active')
          end
        end
        expect(inline_started.wait(1)).to be true
        expect(executing_thread.pop).to equal submitter

        gate.set
        submitter.join(5)
        @inline_receipt.wait(5)
        expect(@inline_receipt.admission).to eq TaskReceipt::ADMISSION_CALLER_RUNS
        expect(@inline_receipt.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls_for(43).size).to eq 1

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end
    end

    describe '#amend_queued_task' do
      it 'replaces a queued task in the same position and expires the old receipt' do
        gate = Event.new
        pool = single_worker_pool(:caller_runs)
        pool.submit_with_receipt { gate.wait; log.record(40, 'active') }
        old41 = pool.submit_with_receipt(&fetch_task(41, 'active'))
        r42 = pool.submit_with_receipt(&fetch_task(42, 'active'))

        expect(old41.admission).to eq TaskReceipt::ADMISSION_QUEUED
        new41 = pool.amend_queued_task(old41, &fetch_task(41, 'all'))

        expect(old41.outcome).to eq TaskReceipt::OUTCOME_REPLACED
        expect(old41.replacement).to equal new41
        expect(new41.admission).to eq TaskReceipt::ADMISSION_QUEUED
        expect(new41.outcome).to be_nil
        expect(pool.queue_length).to eq 2

        expect { pool.amend_queued_task(old41) { nil } }
          .to raise_error(TaskAmendmentError) { |error| expect(error.status).to eq TaskReceipt::Amendment::STALE }

        gate.set
        new41.wait(5)
        r42.wait(5)

        expect(new41.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(r42.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls).to eq [[40, 'active'], [41, 'all'], [42, 'active']]
        expect(log.calls_for(41)).to eq [[41, 'all']]

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'refuses the amendment once a worker took the task and runs the original' do
        started = Event.new
        release = Event.new
        pool = single_worker_pool(:caller_runs)
        old41 = pool.submit_with_receipt do
          started.set
          release.wait
          log.record(41, 'active')
        end
        expect(started.wait(1)).to be true

        expect { pool.amend_queued_task(old41, &fetch_task(41, 'all')) }
          .to raise_error(TaskAmendmentError) { |error| expect(error.status).to eq TaskReceipt::Amendment::TAKEN }

        release.set
        old41.wait(5)
        expect(old41.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls_for(41)).to eq [[41, 'active']]

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'reports unknown receipts and inline caller_runs receipts as not amendable' do
        pool = single_worker_pool(:caller_runs)
        foreign = TaskReceipt.new.assign_task(proc { nil }, [])

        expect { pool.amend_queued_task(foreign) { nil } }
          .to raise_error(TaskAmendmentError) { |error| expect(error.status).to eq TaskReceipt::Amendment::UNKNOWN }

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end

      it 'refuses to amend a task which ran inline on the submitting thread' do
        gate = Event.new
        started = Event.new
        pool = single_worker_pool(:caller_runs)
        pool.submit_with_receipt { gate.wait }
        pool.submit_with_receipt { nil }
        pool.submit_with_receipt { nil }

        inline = nil
        submitter = in_thread do
          inline = pool.submit_with_receipt { started.set; gate.wait }
        end
        expect(started.wait(1)).to be true

        gate.set
        submitter.join(5)
        inline.wait(5)
        expect(inline.admission).to eq TaskReceipt::ADMISSION_CALLER_RUNS
        expect(inline.outcome).to eq TaskReceipt::OUTCOME_COMPLETED

        expect { pool.amend_queued_task(inline) { nil } }
          .to raise_error(TaskAmendmentError) { |error| expect(error.status).to eq TaskReceipt::Amendment::TAKEN }

        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end
    end

    describe 'orderly shutdown with a full queue and an inline overflow task' do
      let(:gate40) { Event.new }
      let(:gate43) { Event.new }
      let(:p43_started) { Event.new }
      let(:p43_thread) { Queue.new }
      let(:pool) { single_worker_pool(:caller_runs) }

      def fill_pool
        r40 = pool.submit_with_receipt { gate40.wait; log.record(40, 'active') }
        old41 = pool.submit_with_receipt(&fetch_task(41, 'active'))
        r42 = pool.submit_with_receipt(&fetch_task(42, 'active'))
        submitter = in_thread do
          @r43 = pool.submit_with_receipt do
            p43_thread << Thread.current
            p43_started.set
            gate43.wait
            log.record(43, 'all')
          end
        end
        expect(p43_started.wait(1)).to be true
        [r40, old41, r42, submitter]
      end

      it 'still accepts a queued amendment after shutdown and keeps order' do
        _r40, old41, r42, submitter = fill_pool
        pool.shutdown

        new41 = pool.amend_queued_task(old41, &fetch_task(41, 'all'))
        expect { pool.amend_queued_task(old41) { nil } }
          .to raise_error(TaskAmendmentError) { |e| expect(e.status).to eq TaskReceipt::Amendment::STALE }

        expect(old41.outcome).to eq TaskReceipt::OUTCOME_REPLACED
        expect(pool.queue_length).to eq 2

        gate40.set
        new41.wait(5)
        r42.wait(5)
        expect(new41.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(r42.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls).to eq [[40, 'active'], [41, 'all'], [42, 'active']]
        expect(log.calls_for(41)).to eq [[41, 'all']]

        gate43.set
        submitter.join(5)
        @r43.wait(5)
        expect(p43_thread.pop).to equal submitter
        expect(@r43.admission).to eq TaskReceipt::ADMISSION_CALLER_RUNS
        expect(@r43.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls_for(43)).to eq [[43, 'all']]

        expect(pool.wait_for_termination(5)).to be true
      end

      it 'dismisses the queued replacement and following task on kill, keeping the old receipt replaced' do
        _r40, old41, r42, submitter = fill_pool
        pool.shutdown
        new41 = pool.amend_queued_task(old41, &fetch_task(41, 'all'))

        pool.kill
        expect(pool.wait_for_termination(5)).to be true

        expect(old41.outcome).to eq TaskReceipt::OUTCOME_REPLACED
        expect(new41.outcome).to eq TaskReceipt::OUTCOME_NOT_RUN
        expect(r42.outcome).to eq TaskReceipt::OUTCOME_NOT_RUN

        gate40.set
        gate43.set
        submitter.join(5)
        @r43.wait(5)
        expect(@r43.admission).to eq TaskReceipt::ADMISSION_CALLER_RUNS
        expect(@r43.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
        expect(log.calls).to eq [[43, 'all']]
      end

      it 'fails the amendment when kill wins, leaving the queued version not_run' do
        _r40, old41, r42, submitter = fill_pool
        pool.shutdown
        pool.kill
        expect(pool.wait_for_termination(5)).to be true

        expect { pool.amend_queued_task(old41, &fetch_task(41, 'all')) }
          .to raise_error(TaskAmendmentError) { |e| expect(e.status).to eq TaskReceipt::Amendment::SHUTDOWN }
        expect(old41.outcome).to eq TaskReceipt::OUTCOME_NOT_RUN
        expect(r42.outcome).to eq TaskReceipt::OUTCOME_NOT_RUN

        gate40.set
        gate43.set
        submitter.join(5)
        @r43.wait(5)
        expect(@r43.outcome).to eq TaskReceipt::OUTCOME_COMPLETED
      end
    end

    describe 'forced kill of an in-flight task' do
      it 'marks an in-flight task interrupted while queued tasks are not_run' do
        gate = Event.new
        started = Event.new
        pool = single_worker_pool(:caller_runs)
        busy = pool.submit_with_receipt { started.set; gate.wait }
        queued = pool.submit_with_receipt { log.record(41, 'active') }
        expect(started.wait(1)).to be true

        pool.kill
        expect(pool.wait_for_termination(5)).to be true

        expect(busy.outcome).to eq TaskReceipt::OUTCOME_INTERRUPTED
        expect(queued.outcome).to eq TaskReceipt::OUTCOME_NOT_RUN
        gate.set
      end
    end

    describe 'submission after the pool has closed' do
      it 'runs a caller_runs replacement inline which fails as an executed task' do
        gate = Event.new
        pool = single_worker_pool(:caller_runs)
        pool.submit_with_receipt { gate.wait }
        pool.shutdown
        gate.set
        expect(pool.wait_for_termination(5)).to be true

        executed = false
        replacement = pool.submit_with_receipt do
          executed = true
          raise 'page 43 business error'
        end

        expect(executed).to be true
        expect(replacement.admission).to eq TaskReceipt::ADMISSION_CALLER_RUNS
        expect(replacement.outcome).to eq TaskReceipt::OUTCOME_FAILED
        expect(replacement.reason).to be_a(RuntimeError)
        expect(replacement.reason.message).to eq 'page 43 business error'
      end

      it 'discards a replacement under :discard without executing it' do
        pool = single_worker_pool(:discard)
        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true

        executed = false
        replacement = pool.submit_with_receipt { executed = true }

        expect(executed).to be false
        expect(replacement.admission).to eq TaskReceipt::ADMISSION_DISCARDED
        expect(replacement.outcome).to eq TaskReceipt::OUTCOME_DISCARDED
      end

      it 'rejects a replacement under :abort while #post keeps raising' do
        pool = single_worker_pool(:abort)
        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true

        executed = false
        replacement = pool.submit_with_receipt { executed = true }

        expect(executed).to be false
        expect(replacement.admission).to eq TaskReceipt::ADMISSION_REJECTED
        expect(replacement.outcome).to eq TaskReceipt::OUTCOME_REJECTED
        expect { pool.post { nil } }.to raise_error(RejectedExecutionError)
      end
    end

    describe 'legacy #post behavior' do
      it 'still returns false on a discarded task and true otherwise' do
        gate = Event.new
        pool = single_worker_pool(:discard)
        expect(pool.post { gate.wait }).to be true
        expect(pool.post { nil }).to be true
        expect(pool.post { nil }).to be true
        expect(pool.post { nil }).to be false

        gate.set
        pool.shutdown
        expect(pool.wait_for_termination(5)).to be true
      end
    end
  end
end
