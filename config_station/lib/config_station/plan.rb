# frozen_string_literal: true

module ConfigStation
  # A candidate publish result for one site: the corrected volume
  # plus the sign-off locations it actually touches.  Each location
  # is counted once, however often the plan writes to it.
  class Plan
    attr_reader :strategy, :data, :touched

    def initialize(strategy:, data:)
      @strategy = strategy
      @data = data
      @touched = []
    end

    def touch(path)
      @touched << path unless @touched.include?(path)
    end

    def touched_count
      @touched.size
    end

    def yaml
      Volume.dump(@data)
    end
  end
end
