# frozen_string_literal: true

module ConfigStation
  # Base error for the limit config station.
  class Error < StandardError; end

  # A volume is not loadable as plain YAML: only scalars, lists and
  # mappings are accepted, while existing aliases and inherited
  # (merge key) values are honored.
  class VolumeError < Error; end
end
