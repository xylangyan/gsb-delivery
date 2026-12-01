require "pathname"

module Reconcile
  ROOT = Pathname.new(__FILE__).dirname.parent
  VERSION = "1.0.0"
end

require_relative "reconcile/loader"
require_relative "reconcile/topology"
require_relative "reconcile/engine"
require_relative "reconcile/report"
require_relative "reconcile/store"
require_relative "reconcile/cli"
