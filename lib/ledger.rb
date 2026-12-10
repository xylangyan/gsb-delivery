require_relative "rollup/ledger"

# Top-level alias for code that references the ledger namespace directly.
Ledger = Rollup::Ledger unless defined?(Ledger)
