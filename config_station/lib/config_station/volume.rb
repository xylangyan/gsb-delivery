# frozen_string_literal: true

require "psych"

module ConfigStation
  # A site's installed volume (装机卷): one YAML document holding only
  # plain scalars, lists and mappings.  Existing aliases and
  # inherited (merge key) values are honored when loading.
  module Volume
    module_function

    # Load a volume, rejecting anything beyond plain scalars, lists
    # and mappings.  Aliases are resolved to the same object.
    def load(yaml)
      data =
        begin
          Psych.safe_load(yaml, aliases: true)
        rescue Psych::Exception => e
          raise VolumeError, "volume is not loadable as plain YAML: #{e.message}"
        end

      unless PlainData.plain?(data)
        raise VolumeError, "volume holds more than plain scalars, lists and mappings"
      end

      data
    end

    # Serialize a plain data graph; shared objects are emitted as
    # anchors and aliases so sharing survives the round trip.
    def dump(data)
      Psych.dump(data)
    end

    # True when +path_a+ and +path_b+ of an already loaded volume are
    # the very same object.  Independent copies with equal values
    # still count as diverged.
    def shared?(data, path_a, path_b)
      a = PlainData.fetch_path(data, path_a)
      b = PlainData.fetch_path(data, path_b)
      !a.equal?(PlainData::MISSING) && a.equal?(b)
    end
  end
end
