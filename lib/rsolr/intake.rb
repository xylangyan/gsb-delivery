# frozen_string_literal: true

# RSolr::Intake — the quota-aware intake desk for batches of classification
# queries.  See `INTAKE_DESK.md` and `data/intake_batch_62439.json` for the
# canonical GSB1109-PERSONAL-62439 scenario.
module RSolr
  module Intake
    # `intake.rb` lives in `<workspace>/lib/rsolr/`, so two levels up is the
    # workspace root.
    ROOT = File.expand_path('../..', __dir__)
    DEFAULT_SPEC = File.join(ROOT, 'data', 'intake_batch_62439.json')
    DEFAULT_OUT = File.join(ROOT, 'reports', 'GSB1109-PERSONAL-62439')
  end
end

require_relative 'intake/codec'
require_relative 'intake/domain'
require_relative 'intake/planner'
require_relative 'intake/receiver'
require_relative 'intake/ledger'
require_relative 'intake/desk'
require_relative 'intake/runner'
require_relative 'intake/report'
require_relative 'intake/cli'
