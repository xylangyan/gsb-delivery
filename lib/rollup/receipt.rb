require_relative "ledger"

# Convenience alias for a signed receipt used by the day ledger reconciliation.
Rollup.const_set(:Receipt, Rollup::Ledger::Receipt) unless defined?(Rollup::Receipt)
