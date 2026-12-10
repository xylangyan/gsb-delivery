# Rollup::Ledger: UTC day reconciliation over signed receipts, time-slice
# constraints and the physical day buckets.
#
# Safe to require directly (`ruby -Ilib -rrollup/ledger`): the core engine uses
# only the Ruby standard library and the in-memory store. When Active Record is
# already loaded and the Rollup model is not, bootstrap the model so the
# `Rollup` namespace is the Active Record class rather than a placeholder.

if defined?(ActiveRecord::Base) && !defined?(Rollup)
  require_relative "../rollup"
end

require_relative "ledger/support"
require_relative "ledger/errors"
require_relative "ledger/time_window"
require_relative "ledger/constraint"
require_relative "ledger/ticket"
require_relative "ledger/receipt"
require_relative "ledger/report"
require_relative "ledger/solver"
require_relative "ledger/store"

if defined?(ActiveRecord::Base)
  require_relative "ledger/active_record_store"
end

require_relative "ledger/audit"
require_relative "ledger/day_account"
require_relative "ledger/daily_ledger"

class Rollup
  module Ledger
    VERSION = "0.1.0"

    class << self
      def new(**options)
        DailyLedger.new(**options)
      end

      def inventory(**options)
        DailyLedger.new(zone: "inventory", **options)
      end

      def setup!(**options)
        DailyLedger.setup!(**options)
      end
    end
  end
end
