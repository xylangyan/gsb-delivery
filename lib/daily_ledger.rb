require_relative "rollup/ledger"

DailyLedger = Rollup::Ledger::DailyLedger unless defined?(DailyLedger)
DailyReconciliation = Rollup::Ledger::DailyLedger unless defined?(DailyReconciliation)
