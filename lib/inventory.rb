require_relative "rollup/ledger"

# Inventory-domain facade aliases for the UTC daily reconciliation ledger.
module Inventory
  DailyLedger = Rollup::Ledger::DailyLedger
  Ledger = Rollup::Ledger::DailyLedger
  Receipt = Rollup::Ledger::Receipt
  SignedReceipt = Rollup::Ledger::Receipt
  TimeSlice = Rollup::Ledger::TimeWindow
  Constraint = Rollup::Ledger::Constraint
  Ticket = Rollup::Ledger::Ticket
  Revocation = Rollup::Ledger::Revocation
  DayReport = Rollup::Ledger::DayReport
  DailyReport = Rollup::Ledger::DayReport
  Publication = Rollup::Ledger::Publication
  Conflict = Rollup::Ledger::Conflict
  Solver = Rollup::Ledger::Solver
  MemoryStore = Rollup::Ledger::MemoryStore
  AuditReport = Rollup::Ledger::AuditReport
end

InventoryLedger = Rollup::Ledger::DailyLedger unless defined?(InventoryLedger)
InventoryDailyReport = Rollup::Ledger::DayReport unless defined?(InventoryDailyReport)
