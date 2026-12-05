$LOAD_PATH.unshift File.expand_path('../../../lib', __FILE__)
require 'aasm'
require 'aasm/workflow'
require_relative '../../examples/shortstack'

module WorkflowAssertions
  def assert(condition, message = nil)
    raise message || 'assertion failed' unless condition
  end

  def refute(condition, message = nil)
    raise message || 'refute failed' if condition
  end
end

class WorkflowPlanTest
  include WorkflowAssertions

  def assert_equal(expected, actual, message = nil)
    assert(expected == actual, message || "expected #{expected.inspect}, got #{actual.inspect}")
  end

  def assert_includes(collection, value, message = nil)
    assert(collection.include?(value), message || "expected #{collection.inspect} to include #{value.inspect}")
  end

  def assert_match(pattern, value, message = nil)
    assert(value.match?(pattern), message || "expected #{value.inspect} to match #{pattern.inspect}")
  end

  def flunk(message = 'flunked')
    raise message
  end

  def setup
    @a = Example::ARecord.new(number: 1)
    @b = Example::BRecord.new(number: 2, bypass: false)
    @a.peer_key = '2'
    @b.peer_key = '1'
    @actions = [
      { number: '1', record: '1', machine: :work, event: :verify },
      { number: '2', record: '2', machine: :work, event: :verify },
      { number: '2b', record: '2', machine: :work, event: :bypass, bypass: true },
      { number: '3', record: '1', machine: :work, event: :finalize, dependencies: %w[1 2b] }
    ]
  end

  def plan(tickets: 1, history: [], b: nil)
    b ||= @b
    AASM::Workflow::Planner.new(
      actions: @actions,
      records: { '1' => @a, '2' => b },
      goals: { '1' => { work: :finalized }, '2' => { work: :checked } },
      tickets: tickets,
      history: history
    ).plan
  end

  def test_ordinary_two_verifies_with_one_ticket_block
    result = plan
    assert result.blocked?
    assert_equal 'no_plan', result.reason.to_s
    rejected = result.blockers.find { |blocker| blocker[:action] == '1' }
    assert rejected
    assert_includes rejected[:failures], 'ticket_ok?'
    assert_equal :checked, result.world.state('2', :work)
    assert_equal 0, result.world.tickets
    assert_equal '2', result.world.ledger.held_ticket_owners.first
  end

  def test_bypass_route_releases_the_ticket
    b = Example::BRecord.new(number: 2, bypass: true)
    b.peer_key = '1'
    result = plan(tickets: 1, b: b)
    assert result.success?
    assert_equal %w[1 2b 3], result.action_ids
    steps = result.steps
    assert_equal 1, steps[0][:tickets_before]
    assert_equal 0, steps[0][:tickets_after]
    assert_equal 0, steps[1][:tickets_before]
    assert_equal 0, steps[2][:tickets_before]
    assert_equal 1, steps[2][:tickets_after]
    assert_equal :finalized, result.world.state('1', :work)
    assert_equal :checked, result.world.state('2', :work)
  end

  def test_bypass_replay_is_faithful
    b = Example::BRecord.new(number: 2, bypass: true)
    b.peer_key = '1'
    result = plan(tickets: 1, b: b)
    replay = result.replay({ '1' => @a, '2' => b }, tickets: 1)
    assert_equal 1, replay.tickets
  end

  def test_plan_replay_detects_tampered_steps
    b = Example::BRecord.new(number: 2, bypass: true)
    b.peer_key = '1'
    result = plan(tickets: 1, b: b)
    tampered = AASM::Workflow::Plan.new(status: :ok, world: result.world,
                                        steps: result.steps[0..1], selected: [])
    begin
      tampered.replay({ '1' => @a, '2' => b }, tickets: 1)
      flunk 'tampered plan replayed'
    rescue AASM::Workflow::ReplayMismatch => error
      assert_match(/final resources/, error.message)
    end
  end

  def test_recorded_rejection_is_not_rewritten
    history = [{ action: '2', record: '2', machine: :work, event: :verify,
                 guard: 'ticket_ok?', result: :rejected }]
    result = plan(tickets: 0, history: history)
    assert result.blocked?
    assert_equal 'history_mismatch', result.reason.to_s
    assert_equal 'history_result_mismatch', result.blockers.first[:kind].to_s
  end

  def test_withdrawn_bypass_reports_mutual_wait
    b = Example::BRecord.new(number: 2, bypass: true)
    b.peer_key = '1'
    result = AASM::Workflow::Planner.new(
      actions: @actions,
      records: { '1' => @a, '2' => b },
      goals: { '1' => { work: :finalized }, '2' => { work: :checked } },
      tickets: 1,
      bypass: [{ record: '2', machine: :work, enabled: false }]
    ).plan
    assert result.blocked?
    verify = result.blockers.find { |blocker| blocker[:action] == '1' }
    assert verify
    assert_includes verify[:failures], 'ticket_ok?'
    byp = result.blockers.find { |blocker| blocker[:action] == '2b' }
    assert_equal 'bypass_withdrawn', byp[:result].to_s
  end
end
