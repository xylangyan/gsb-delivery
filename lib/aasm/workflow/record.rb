# frozen_string_literal: true

module AASM
  module Workflow
    # Helpers for records that participate in offline planning.
    #
    # The module does not run any events itself. Guards and callbacks call
    # these helpers while AASM fires an event on the record's local twin.
    module Record
      module Hooks
        attr_accessor :workflow_world

        def workflow_terms
          []
        end

        def workflow_state
          workflow_machine_names.to_h { |name| [name, aasm(name).current_state] }
        end

        def workflow_signature
          nil
        end

        def workflow_machine_names
          AASM::StateMachineStore.fetch(self.class, true).machine_names.map(&:to_sym)
        end

        def workflow_active_action
          AASM::Workflow::Context.action
        end

        def workflow_active_action_id
          AASM::Workflow::Context.action_id
        end

        def workflow_ledger
          workflow_world&.ledger
        end

        def workflow_tickets_left
          ledger = workflow_ledger
          ledger ? ledger.tickets : 0
        end

        def workflow_ticket_available?
          ledger = workflow_ledger
          ledger ? ledger.ticket_available? : false
        end

        def workflow_ticket_held?(action_id = workflow_active_action_id)
          ledger = workflow_ledger
          return false unless ledger
          receipt = ledger.receipt_for(action_id)
          !!(receipt && receipt.held?)
        end

        def workflow_slip_available?(kind, source_action_id: nil)
          ledger = workflow_ledger
          ledger ? ledger.slip_available?(kind, source_action_id: source_action_id) : false
        end

        def workflow_claim_ticket!
          ledger = workflow_ledger
          raise AASM::Workflow::Error, 'no workflow world is active' unless ledger
          ledger.claim_ticket(action_id: workflow_active_action_id, owner: workflow_world.key_for(self))
        end

        def workflow_release_ticket!(receipt: nil, to: nil)
          ledger = workflow_ledger
          raise AASM::Workflow::Error, 'no workflow world is active' unless ledger
          receipt ||= ledger.receipt_for(workflow_active_action_id)
          raise AASM::Workflow::Ledger::InvalidReceiptError, 'no ticket receipt to return' unless receipt
          ledger.release_ticket(receipt, to: to)
        end

        def workflow_issue_slip!(kind, once: true)
          ledger = workflow_ledger
          raise AASM::Workflow::Error, 'no workflow world is active' unless ledger
          ledger.issue_slip(kind: kind, source_action_id: workflow_active_action_id, once: once)
        end

        def workflow_consume_slip!(kind, source_action_id: nil)
          ledger = workflow_ledger
          raise AASM::Workflow::Error, 'no workflow world is active' unless ledger
          ledger.consume_slip(kind, action_id: workflow_active_action_id, source_action_id: source_action_id)
        end

        def workflow_guard_failures(machine, event)
          definition = self.class.aasm(machine).state_machine.events[event.to_sym]
          return [] unless definition

          definition.transitions_from_state(aasm(machine).current_state).map do |transition|
            transition.failures.clear
            transition.allowed?(self)
            failures = transition.failures.map(&:to_s)
            { from: transition.from, to: transition.to, failures: failures }
          end
        end

        def workflow_binding_option(machine, event)
          definition = self.class.aasm(machine).state_machine.events[event.to_sym]
          definition && definition.options[:binding_event]
        end
      end

      def self.included(base)
        base.include(Hooks)
      end
    end
  end
end
