# frozen_string_literal: true

# Offline archive reconstruction toolkit for GSB1109-PERSONAL-60099.
#
# Loads the local http gem snapshot from the workspace `lib/` when this file is
# required directly, so the replay always exercises the repository's own
# Redirector and Request rather than a gem installed elsewhere.
lib_dir = File.expand_path("../../lib", __dir__)
$LOAD_PATH.unshift(lib_dir) unless $LOAD_PATH.include?(lib_dir)

require "http"

require_relative "gsb_archive/archive"
require_relative "gsb_archive/transport"
require_relative "gsb_archive/replay"
require_relative "gsb_archive/attribution"
require_relative "gsb_archive/report"
require_relative "gsb_archive/runner"
