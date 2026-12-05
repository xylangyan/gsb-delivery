# frozen_string_literal: true

require 'aasm'
require 'aasm/workflow'

module Example
  AASM::Configuration.hide_warnings = true

  class HandoffRecord
    include AASM
    include AASM::Workflow::Record

    attr_reader :number

    def initialize(number:, bypass: false)
      @number = number
      @bypass_granted = bypass
    end

    def peer_key=(key)
      @peer_key = key.to_s
    end

    def workflow_world=(world)
      @workflow_world = world
      @peer = world && @peer_key && world.records[@peer_key]
    end

    def ticket_ok?
      workflow_ticket_available?
    end

    def peer_checked?
      @peer && @peer.aasm(:work).current_state == :checked
    end

    def workflow_bypass_active?(machine)
      return false if @workflow_bypass_withdrawn
      @workflow_bypass_granted || @bypass_granted
    end

    def workflow_preapprove(machine)
      @workflow_bypass_granted = true
    end

    def workflow_withdraw(machine)
      @workflow_bypass_withdrawn = true
    end

    def workflow_before_clone(copy)
      copy.instance_variable_set(:@workflow_bypass_granted, @workflow_bypass_granted)
      copy.instance_variable_set(:@workflow_bypass_withdrawn, @workflow_bypass_withdrawn)
      copy.instance_variable_set(:@workflow_world, nil)
    end

    def acquire_ticket
      workflow_claim_ticket!
    end

    def release_held_ticket
      workflow_release_ticket!(receipt: workflow_held_receipt)
    end

    def workflow_held_receipt
      return nil unless workflow_world
      workflow_world.ledger.held_receipts(owner: workflow_world.key_for(self)).first
    end

    def issue_signature
      workflow_issue_slip!(:signature)
    end

    def consume_signature
      workflow_consume_slip!(:signature, source_action_id: '1')
    end

    def signature_ok?
      workflow_slip_available?(:signature, source_action_id: '1')
    end
  end

  class ARecord < HandoffRecord
    aasm :work, whiny_transitions: false do
      state :raw, initial: true
      state :checked
      state :finalized

      event :verify, binding_event: :gather_ticket, after: :issue_signature do
        transitions from: :raw, to: :checked, guard: :ticket_ok?
      end
      event :finalize, after: :release_held_ticket do
        transitions from: :checked, to: :finalized, guard: :peer_checked?
      end
    end

    aasm :ticket, whiny_transitions: false do
      state :idle, initial: true
      state :held
      state :returned

      event :gather_ticket, after: :acquire_ticket do
        transitions from: :idle, to: :held
      end
      event :return_ticket do
        transitions from: :held, to: :returned
      end
    end
  end

  class BRecord < HandoffRecord
    aasm :work, whiny_transitions: false do
      state :raw, initial: true
      state :checked

      event :verify, binding_event: :gather_ticket do
        transitions from: :raw, to: :checked, guard: :ticket_ok?
      end
      event :bypass, after: :consume_signature do
        transitions from: :raw, to: :checked, guard: :signature_ok?
      end
    end

    aasm :ticket, whiny_transitions: false do
      state :idle, initial: true
      state :held
      state :returned

      event :gather_ticket, after: :acquire_ticket do
        transitions from: :idle, to: :held
      end
      event :return_ticket do
        transitions from: :held, to: :returned
      end
    end
  end
end
