# frozen_string_literal: true

module AASM
  # Offline, local-twin planning for work handoff and inspection tickets.
  #
  # A Planner copies the records it is given, executes ordinary AASM events
  # against those copies, and returns a replayable Plan. It never touches the
  # production records or any external service.
  module Workflow
  end
end

require 'aasm'
require 'concurrent/map'
require 'aasm/workflow/support'
require 'aasm/workflow/ledger'
require 'aasm/workflow/record'
require 'aasm/workflow/record_cloner'
require 'aasm/workflow/world'
require 'aasm/workflow/plan'
require 'aasm/workflow/planner'

AASM::Core::Invoker.prepend(AASM::Workflow::InvokerObservation)
AASM::Core::Event.prepend(AASM::Workflow::EventObservation)

AASM::Core::Transition.prepend(AASM::Workflow::TransitionObservation)
