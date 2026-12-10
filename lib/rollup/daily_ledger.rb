require_relative "ledger"

# Convenience alias: Rollup::DailyLedger is the UTC day reconciliation facade
# implemented by Rollup::Ledger::DailyLedger.
Rollup.const_set(:DailyLedger, Rollup::Ledger::DailyLedger) unless defined?(Rollup::DailyLedger)
