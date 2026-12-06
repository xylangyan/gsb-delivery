# frozen_string_literal: true

require "json"
require "digest"
require "marc"

require_relative "errata/errors"
require_relative "errata/patch_sheet"
require_relative "errata/raw_record"
require_relative "errata/patcher"
require_relative "errata/job"

module Errata
  VERSION = "1.0.0"
end
