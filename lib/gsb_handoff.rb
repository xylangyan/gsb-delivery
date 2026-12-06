# frozen_string_literal: true

require 'set'
require 'json'

require_relative 'gsb_handoff/clock'
require_relative 'gsb_handoff/binding'
require_relative 'gsb_handoff/supplement'
require_relative 'gsb_handoff/document'
require_relative 'gsb_handoff/outbound'
require_relative 'gsb_handoff/diff'
require_relative 'gsb_handoff/permissions'
require_relative 'gsb_handoff/shift'
require_relative 'gsb_handoff/optimizer'
require_relative 'gsb_handoff/scenario'
require_relative 'gsb_handoff/builder'
require_relative 'gsb_handoff/cli'

# GsbHandoff implements the offline CookieJar -> cookies.txt handoff,
# binding-verified sub-second supplement restoration, multi-shift
# outbound replay with native CookieJar semantics, and the two-layer
# permit cost optimizer.
module GsbHandoff
  VERSION = '1.0.0'

  FIXTURE_CLOCK_ANCHOR_UNIX = 1_893_456_000 # 2030-01-01T00:00:00Z, a synthetic future clock
end
