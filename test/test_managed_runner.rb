require_relative "helper"
require_relative "support/managed/managed_volume_store"
require_relative "support/managed/managed_tracking_source"
require_relative "support/managed/managed_ticket_destination"
require_relative "support/managed/managed_close_yielding_transform"
require_relative "support/test_enumerable_source"
require_relative "support/test_array_destination"

class FirstTicketDestination < ManagedTicketDestination
end

class SecondTicketDestination < ManagedTicketDestination
end

class TestManagedRunner < Kiba::Test
  def setup
    @store = ManagedVolumeStore.new
    @counters = {source_iterated: 0}
    @lifecycle = []
    @post_process_ran = false
  end

  def build_constructor_failure_job(fail_first_revoke:)
    store = @store
    counters = @counters
    post_process_flag = -> { @post_process_ran = true }

    @store.fail_revoke(:C, 1) if fail_first_revoke

    Kiba.parse do
      pre_process do
        store.acquire(:A)
        Kiba::Managed.register(:A, store.revoker_for(:A))
        store.acquire(:D)
        Kiba::Managed.register(:D, store.revoker_for(:D))
      end

      source ManagedTrackingSource, [{id: "row-1"}], counters

      destination FirstTicketDestination, "first", store, {ticket: :B, depends_on: :A}
      destination SecondTicketDestination, "second", store, {
        ticket: :C,
        depends_on: :B,
        fail_in_constructor: true,
        constructor_message: "second destination blew up"
      }

      post_process { post_process_flag.call }
    end
  end

  def test_constructor_failure_records_receipt_and_rolls_back_in_dependency_order
    receipt = Kiba::Managed.run(build_constructor_failure_job(fail_first_revoke: true))

    assert_equal :failed, receipt.status
    assert_equal(
      {phase: :destination_instantiation, component: :SecondTicketDestination},
      receipt.first_failure.fetch(:location)
    )

    # construction failed before any source iteration, row delivery or post process
    assert_equal 0, @counters[:source_iterated]
    assert_equal [], receipt.attempted_rows
    assert_equal [], receipt.acknowledged
    refute @post_process_ran

    # pre_process and both destination constructors were entered
    assert_includes receipt.entered, {phase: :pre_process, component: :block}
    assert_includes receipt.entered, {phase: :destination_instantiation, component: :FirstTicketDestination}
    assert_includes receipt.entered, {phase: :destination_instantiation, component: :SecondTicketDestination}

    pass = receipt.cleanup_passes.fetch(0)
    assert_equal :failure, pass.fetch(:trigger)
    by_key = pass.fetch(:results).each_with_object({}) { |result, memo| memo[result.fetch(:key)] = result }

    # leaves-first order C, B, A with independent D interleaved by acquisition
    assert_equal [:C, :B, :D, :A], pass.fetch(:results).map { |result| result.fetch(:key) }

    assert_equal :held, by_key.fetch(:C).fetch(:status)
    assert_equal :revoker_failed, by_key.fetch(:C).fetch(:reason)
    assert_equal 1, by_key.fetch(:C).fetch(:attempts)

    assert_equal :held, by_key.fetch(:B).fetch(:status)
    assert_equal :blocked_by_dependency, by_key.fetch(:B).fetch(:reason)
    assert_equal [:C], by_key.fetch(:B).fetch(:blocked_by)

    assert_equal :held, by_key.fetch(:A).fetch(:status)
    assert_equal [:B], by_key.fetch(:A).fetch(:blocked_by)

    # independent D is still released in the same round
    assert_equal :revoked, by_key.fetch(:D).fetch(:status)

    assert @store.held?(:A) && @store.held?(:B) && @store.held?(:C)
    assert @store.released?(:D)

    held = receipt.held_tickets.each_with_object({}) { |entry, memo| memo[entry.fetch(:key)] = entry }
    assert_equal [:C, :B, :A], held.keys
    assert_equal :revoker_failed, held.fetch(:C).fetch(:reason)
    assert_equal :blocked_by_dependency, held.fetch(:B).fetch(:reason)
    assert_equal :blocked_by_dependency, held.fetch(:A).fetch(:reason)
  end

  def test_resume_only_releases_still_held_tickets_and_does_not_touch_the_pipeline
    receipt = Kiba::Managed.run(build_constructor_failure_job(fail_first_revoke: true))
    assert receipt.resumable?

    resumed = Kiba::Managed.resume(receipt)

    assert_same receipt, resumed
    assert_equal 2, resumed.cleanup_passes.size
    second_pass = resumed.cleanup_passes.fetch(1)
    assert_equal :resume, second_pass.fetch(:trigger)

    # only the still-held chain is retried; already-revoked D is absent
    assert_equal [:C, :B, :A], second_pass.fetch(:results).map { |result| result.fetch(:key) }
    assert(second_pass.fetch(:results).all? { |result| result.fetch(:status) == :revoked })

    assert @store.released?(:A) && @store.released?(:B) && @store.released?(:C) && @store.released?(:D)
    # C revoked on its second attempt; everything else once
    assert_equal 2, @store.revoke_attempts.fetch(:C)
    assert_equal 1, @store.revoke_attempts.fetch(:B)
    assert_equal 1, @store.revoke_attempts.fetch(:A)
    assert_equal 1, @store.revoke_attempts.fetch(:D)

    # a resume never re-reads the source, re-sends rows or runs post_process
    assert_equal 0, @counters[:source_iterated]
    assert_equal [], resumed.attempted_rows
    refute @post_process_ran
    refute resumed.resumable?
  end

  def test_close_failure_keeps_prior_acknowledgement_and_emits_tail_rows_once
    store = @store
    counters = @counters
    lifecycle = @lifecycle
    post_process_flag = -> { @post_process_ran = true }

    job = Kiba.parse do
      pre_process do
        store.acquire(:A)
        Kiba::Managed.register(:A, store.revoker_for(:A))
      end

      source ManagedTrackingSource, [{id: "row-1"}], counters

      transform ManagedCloseYieldingTransform, [{tail: 1}, {tail: 2}], lifecycle

      destination FirstTicketDestination, "first", store, {ticket: :B, depends_on: :A}
      destination SecondTicketDestination, "second", store, {
        ticket: :C,
        depends_on: :B,
        fail_close: true
      }

      post_process { post_process_flag.call }
    end

    receipt = Kiba::Managed.run(job)

    assert_equal :failed, receipt.status
    assert_equal(
      {phase: :destination_close, component: :SecondTicketDestination},
      receipt.first_failure.fetch(:location)
    )

    # the first destination settled normally and stays acknowledged (real history)
    assert_equal [:FirstTicketDestination], receipt.acknowledged

    delivered = receipt.attempted_rows.map { |entry| entry.fetch(:row) }
    assert_equal [{id: "row-1"}, {tail: 1}, {tail: 2}], delivered
    # tail rows produced and attempted exactly once
    assert_equal 1, delivered.count({tail: 1})
    assert_equal [:transform_close], lifecycle

    # failure happened before post_process
    refute @post_process_ran

    # cleanup releases still-held tickets without invoking a normal close again
    pass = receipt.cleanup_passes.fetch(0)
    assert(pass.fetch(:results).all? { |result| result.fetch(:status) == :revoked })
    assert_equal [:transform_close], lifecycle
  end

  def test_happy_path_follows_standard_lifecycle_without_cleanup
    store = @store
    lifecycle = @lifecycle
    destination_array = []
    post_process_flag = -> { @post_process_ran = true }

    job = Kiba.parse do
      pre_process do
        store.acquire(:A)
        Kiba::Managed.register(:A, store.revoker_for(:A))
      end

      source TestEnumerableSource, [1, 2]
      transform(ManagedCloseYieldingTransform, [3], lifecycle)
      destination TestArrayDestination, destination_array

      post_process { post_process_flag.call }
    end

    receipt = Kiba::Managed.run(job)

    assert_equal :completed, receipt.status
    assert_equal [1, 2, 3], destination_array
    assert_includes receipt.acknowledged, :TestArrayDestination
    assert @post_process_ran
    assert_equal [], receipt.cleanup_passes
    assert_nil receipt.first_failure
  end

  def test_shared_resource_reference_is_a_single_ticket
    store = @store
    job = Kiba.parse do
      pre_process do
        store.acquire(:shared)
        Kiba::Managed.register(:shared, store.revoker_for(:shared))
        # a second reference to the same physical resource
        Kiba::Managed.register(:shared, store.revoker_for(:shared))
      end
      source TestEnumerableSource, []
    end

    receipt = Kiba::Managed.run(job)
    assert_equal 1, receipt.ledger.tickets.size
    assert_equal [:shared], receipt.ledger.tickets.map(&:key)
  end

  def test_register_outside_managed_run_is_rejected
    assert_raises(RuntimeError) { Kiba::Managed.register(:nowhere, -> {}) }
  end

  def test_standard_runner_entry_point_is_unchanged
    rows = []
    Kiba.run do
      source TestEnumerableSource, [1, 2, 3]
      destination TestArrayDestination, rows
    end
    assert_equal [1, 2, 3], rows
    assert_nil Kiba::Managed::Run.current
  end

  def test_managed_runner_is_selectable_through_standard_job_config
    store = @store
    destination_array = []
    job = Kiba.parse do
      extend Kiba::DSLExtensions::Config
      config :kiba, runner: Kiba::Managed::ManagedRunner

      pre_process do
        store.acquire(:A)
        Kiba::Managed.register(:A, store.revoker_for(:A))
      end
      source TestEnumerableSource, [9]
      destination TestArrayDestination, destination_array
    end

    receipt = Kiba.run(job)
    assert_instance_of Kiba::Managed::Receipt, receipt
    assert_equal :completed, receipt.status
    assert_equal [9], destination_array
    assert_nil Kiba::Managed::Run.current
  end
end
