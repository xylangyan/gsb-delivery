# frozen_string_literal: true

require_relative 'audit/logical_cell'
require_relative 'audit/history'
require_relative 'audit/ledger'
require_relative 'audit/solver'
require_relative 'audit/reconciliation'

module DBF
  # Audit reconciles two-shift inventory ledgers whose two logical columns
  # record the entry and exit inspection checkpoints. See DBF::Audit::Ledger.
  module Audit
    # Convenience builder.
    #
    # @example
    #   ledger = DBF::Audit.ledger(gates: 2, shifts: [:early, :late])
    def self.ledger(**kwargs)
      Ledger.new(**kwargs)
    end
  end
end
