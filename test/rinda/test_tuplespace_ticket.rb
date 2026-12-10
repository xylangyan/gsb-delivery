# frozen_string_literal: false
require 'test/unit'
require 'rinda/tuplespace'

# Coverage for the multi-position, identity-aware and fair tuple-space
# semantics.  Everything runs in-process, so no DRb sockets are needed.

class TestTupleSpaceTicket < Test::Unit::TestCase

  def setup
    @ts = Rinda::TupleSpace.new(0.05)
  end

  def teardown
    @ts.instance_eval do
      if @keeper && @keeper.alive?
        @keeper.kill
        @keeper.join
      end
    end
  end

  def join_thread(thread, timeout = 3)
    thread.join(timeout)
    refute(thread.alive?, 'worker thread unexpectedly still alive')
    thread.value
  end

  # Every real shelving has its own source/identity even for equal values.

  def test_equal_values_have_distinct_identities
    first = @ts.write([:bolt, 5])
    second = @ts.write([:bolt, 5])
    assert_not_equal(first.identity, second.identity)
    assert_equal(first.source + 1, second.source)
    assert_equal(2, @ts.read_all([:bolt, nil]).size)
  end

  # A ticket only settles as a unit once every position is paired.

  def test_ticket_settles_atomically_when_complete
    ticket = Thread.new { @ts.take_all([[:gauge, nil], [:gauge, nil]]) }
    sleep 0.05
    assert(ticket.alive?)
    @ts.write([:gauge, 1])
    sleep 0.05
    assert(ticket.alive?, 'ticket must wait while still missing a position')
    @ts.write([:gauge, 2])
    values = join_thread(ticket)
    assert_equal([[:gauge, 1], [:gauge, 2]], values.sort_by(&:last))
    assert_equal([], @ts.read_all([:gauge, nil]))
  end

  # One original can never fill two positions of the same ticket.

  def test_one_original_cannot_fill_two_positions
    @ts.write([:shared, 9])
    result = Thread.new do
      @ts.take_all([[:shared, nil], [:shared, nil]], 0.15)
    rescue Rinda::RequestExpiredError
      :expired
    end
    assert_equal(:expired, join_thread(result, 1))
    assert_equal(1, @ts.read_all([:shared, nil]).size)
  end

  # A pinned position only accepts that exact identity; an approval only
  # matters for an unpinned position.

  def test_pinned_identity_and_approved_substitute
    original = @ts.write([:part, 'A'])
    @ts.write([:part, 'B'])
    approve_b = ->(entry) { entry.value[1] == 'B' }

    pinned = @ts.take_all([{ template: [:part, nil], pinned: original.identity }])
    assert_equal([[:part, 'A']], pinned)
    assert_equal(:taken, @ts.destination(original.identity)[:state])

    substitute = @ts.take_all([{ template: [:part, nil], approved: approve_b }])
    assert_equal([[:part, 'B']], substitute)

    re_original = @ts.write([:part, 'A'])
    @ts.write([:part, 'B'])
    again = @ts.take_all([{ template: [:part, nil],
                            pinned: re_original.identity, approved: approve_b }])
    assert_equal([[:part, 'A']], again, 'a pinned position ignores an approval')
  end

  def test_unapproved_substitute_is_rejected
    @ts.write([:only, 'C'])
    never = ->(entry) { entry.value[1] == 'NEVER' }
    result = Thread.new do
      @ts.take_all([{ template: [:only, nil], approved: never }], 0.12)
    rescue Rinda::RequestExpiredError
      :expired
    end
    assert_equal(:expired, join_thread(result, 1))
    assert_equal(1, @ts.read_all([:only, nil]).size)
  end

  # An early incomplete ticket is skipped so a later, already complete request
  # can finish this round.

  def test_incomplete_early_ticket_yields_to_complete_later_take
    @ts.write([:need_x, 1])
    early = Thread.new do
      @ts.take_all([[:need_x, nil], [:need_y, nil]], 3)
    end
    sleep 0.05
    later = Thread.new { @ts.take([:need_x, 1]) }
    assert_equal([:need_x, 1], join_thread(later))
    assert(early.alive?, 'early ticket is still short a piece')

    @ts.write([:need_x, 1])
    @ts.write([:need_y, 2])
    assert_equal([[:need_x, 1], [:need_y, 2]], join_thread(early))
  end

  # Ordinary takes are waiting requests too and keep acceptance order.

  def test_fifo_among_ordinary_takes
    first = Thread.new { @ts.take([:r, nil]) }
    second = Thread.new { @ts.take([:r, nil]) }
    sleep 0.05
    @ts.write([:r, 1])
    @ts.write([:r, 2])
    assert_equal([[:r, 1], [:r, 2]], [join_thread(first), join_thread(second)])
  end

  # Backtracking finds an assignment a naive greedy would miss, and all plans
  # are enumerated for fair choice.

  def test_ticket_planning_backtracks_and_enumerates_plans
    ex = @ts.send(:create_entry, [:t, 'x'], nil)
    ey = @ts.send(:create_entry, [:t, 'y'], nil)
    either = Rinda::PositionSpec.new([:t, /x|y/])
    only_x = Rinda::PositionSpec.new([:t, 'x'])
    ticket = Rinda::TicketWaitEntry.new(@ts, [either, only_x], 1, nil)

    plan = ticket.plan([ex, ey])
    assert_equal(['y', 'x'], plan.map { |entry| entry.value[1] })

    entries = [1, 2, 3].map { |n| @ts.send(:create_entry, [:k, n], nil) }
    wild = Rinda::PositionSpec.new([:k, nil])
    two_positions = Rinda::TicketWaitEntry.new(@ts, [wild, wild], 2, nil)
    plans = two_positions.all_plans(entries)
    assert_equal(6, plans.size)
    assert(plans.all? { |p| p.map(&:identity).uniq.size == 2 })
  end

  # When an early ticket has several complete plans it prefers the one that
  # still lets the earliest-accepted later waiter finish too.

  def test_scheduler_accommodates_earliest_later_waiter
    bag = @ts.instance_variable_get(:@bag)
    [1, 2, 3].each do |n|
      bag.push(@ts.send(:create_entry, [:m, n], nil))
    end
    wild = Rinda::PositionSpec.new([:m, nil])
    early = Rinda::TicketWaitEntry.new(@ts, [wild, wild], 1, nil)
    later = Rinda::WaitTemplateEntry.new(@ts, [:m, 3], nil)
    later.sequence = 2
    @ts.send(:enqueue_wait, early)
    @ts.send(:enqueue_wait, later)

    @ts.send(:schedule_waiters)

    assert(early.delivered?, 'early ticket is settled')
    assert(later.delivered?, 'later waiter is settled in the same scheduling pass')
    assert_equal([:m, 3], later.found)
    assert_not_include(early.found.map { |value| value[1] }, 3)
    # All three originals were consumed exactly once across the two waiters.
    consumed = early.found.map { |value| value[1] } + [later.found[1]]
    assert_equal([1, 2, 3], consumed.sort)
    assert_equal([], bag.live_entries)
  end

  # A write that is already expired fabricates no shelving and no source id.

  def test_expired_write_creates_nothing
    before = @ts.source_counter
    probe = @ts.write([:flash, 1], true)
    assert_nil(probe.identity)
    assert_equal([], @ts.read_all([:flash, nil]))
    assert_equal(before, @ts.source_counter)
  end

  def test_expiry_rewrite_identity_and_renewal
    fresh = @ts.write([:keep, 7], 0.08)
    identity = fresh.identity
    sleep 0.16
    assert_equal(:expired, @ts.destination(identity)[:state])

    again = @ts.write([:keep, 7])
    assert_not_equal(identity, again.identity)

    assert_raise(Rinda::RequestExpiredError) { @ts.renew(identity, 10) }
    renewed = @ts.renew(again.identity, 5)
    assert(renewed.alive?)
  end

  # Failed, canceled and empty waits must not add ledger in/out records.

  def test_no_phantom_ledger_records
    baseline = @ts.history.size
    Thread.new do
      @ts.take([:ghost, nil], 0.08)
    rescue Rinda::RequestExpiredError
      :expired
    end.join
    assert_equal(baseline, @ts.history.size)

    canceled = Thread.new do
      @ts.take([:ghost3, nil], 5) { |waiter| Thread.new { waiter.cancel } }
    rescue Rinda::RequestCanceledError
      :canceled
    end
    assert_equal(:canceled, join_thread(canceled))
    assert_equal(baseline, @ts.history.size)
  end

  # Notifications only reflect real movements, never empty waits.

  def test_notifications_reflect_only_real_movements
    observer = @ts.notify(nil, [nil, nil])
    events = []
    listener = Thread.new { observer.each { |event| events << event[0] } }
    sleep 0.05

    @ts.write([:evt, 1])
    @ts.take([:evt, 1])
    sleep 0.1
    assert_include(events, 'write')
    assert_include(events, 'take')

    marker = events.size
    Thread.new do
      @ts.take([:evt_none, nil], 0.08)
    rescue Rinda::RequestExpiredError
      :expired
    end.join
    sleep 0.1
    assert_equal(marker, events.size)
    listener.kill
  end

  # Pre-checks suggest candidates without removing them; the formal checkout
  # still validates real liveness.

  def test_preview_and_liveness_revalidation
    @ts.write([:pv, 1])
    @ts.write([:pv, 1])
    suggested = @ts.preview([[:pv, nil]])
    assert_equal(2, suggested.first.size)
    assert_equal(2, @ts.read_all([:pv, nil]).size)

    doomed = @ts.write([:doom, 8], 0.05)
    sleep 0.12
    assert_equal(:expired, @ts.destination(doomed.identity)[:state])
    assert_raise(Rinda::RequestExpiredError) { @ts.take([:doom, 8], 0.02) }
  end

  def test_destination_history_and_shelf_state
    original = @ts.write([:prov, 'x'])
    live = @ts.destination(original.identity)
    assert_equal(:on_shelf, live[:state])
    assert(live[:expires])

    @ts.take([:prov, 'x'])
    taken = @ts.destination(original.identity)
    assert_equal(:taken, taken[:state])
    assert_not_nil(taken[:sequence])
    assert_equal(['write', 'take'],
                 @ts.history(original.identity).map { |record| record[:event] })

    assert_equal(:unknown, @ts.destination(999_999)[:state])
    assert(@ts.shelf_state.all? { |item| item[:identity] && item[:value] })
  end

  # The legacy single-tuple API keeps working alongside the new entry points.

  def test_legacy_read_and_take_still_work
    @ts.write([:legacy, 1], 5)
    assert_equal([:legacy, 1], @ts.read([:legacy, 1]))
    assert_equal([[:legacy, 1]], @ts.read_all([:legacy, nil]))
    assert_equal([:legacy, 1], @ts.take([:legacy, 1]))
    assert_equal([], @ts.read_all([:legacy, nil]))
  end

end
