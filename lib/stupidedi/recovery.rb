# frozen_string_literal: true
require "set"
require "digest"

module Stupidedi
  module Recovery
    autoload :Definition,    "stupidedi/recovery/definition"
    autoload :WearTok,       "stupidedi/recovery/damage"
    autoload :Substitution,  "stupidedi/recovery/damage"
    autoload :SegmentReader, "stupidedi/recovery/segment_reader"
    autoload :Hypothesis,    "stupidedi/recovery/hypothesis"
    autoload :Roll,          "stupidedi/recovery/roll"
    autoload :Archive,       "stupidedi/recovery/archive"
    autoload :Ingestor,      "stupidedi/recovery/ingestor"
  end
end
