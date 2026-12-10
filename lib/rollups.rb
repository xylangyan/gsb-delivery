# dependencies
require "active_support"
require "groupdate"

ActiveSupport.on_load(:active_record) do
  # must come first
  require_relative "rollup"

  require_relative "rollup/model"
  extend Rollup::Model
  Rollup.rollup_column = :time

  # modules
  require_relative "rollup/aggregator"
  require_relative "rollup/utils"
  require_relative "rollup/version"

  # UTC day ledger reconciliation over signed receipts and time-slice constraints
  require_relative "rollup/ledger"

  Rollup.const_set(:DailyLedger, Rollup::Ledger::DailyLedger) unless defined?(Rollup::DailyLedger)
  Rollup.const_set(:Receipt, Rollup::Ledger::Receipt) unless defined?(Rollup::Receipt)
end
