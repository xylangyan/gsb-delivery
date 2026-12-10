# frozen_string_literal: true

module ConfigStation
  # Helpers for the plain data (scalars, lists and mappings) that
  # site volumes are allowed to hold.
  module PlainData
    # Sentinel for a path that does not resolve in a volume.
    MISSING = Object.new

    module_function

    # Only plain scalars, lists and mappings may appear in a volume.
    def plain?(node)
      case node
      when Hash
        node.all? { |key, value| plain?(key) && plain?(value) }
      when Array
        node.all? { |value| plain?(value) }
      when String, Integer, Float, true, false, nil
        true
      else
        false
      end
    end

    # Copy a plain data graph, preserving sharing: objects aliased
    # more than once in the source stay the same object in the copy.
    def deep_dup(node, seen = {})
      case node
      when Hash
        return seen[node.object_id] if seen.key?(node.object_id)

        copy = {}
        seen[node.object_id] = copy
        node.each { |key, value| copy[deep_dup(key, seen)] = deep_dup(value, seen) }
        copy
      when Array
        return seen[node.object_id] if seen.key?(node.object_id)

        copy = []
        seen[node.object_id] = copy
        node.each { |value| copy << deep_dup(value, seen) }
        copy
      else
        node
      end
    end

    # Freeze a whole graph in place.  Shared objects are frozen once
    # and stay shared; cycles through aliases are tolerated.
    def deep_freeze(node, seen = {})
      return node if seen[node.object_id]

      seen[node.object_id] = true
      case node
      when Hash
        node.each do |key, value|
          deep_freeze(key, seen)
          deep_freeze(value, seen)
        end
      when Array
        node.each { |value| deep_freeze(value, seen) }
      end
      node.freeze
    end

    # Walk a chain of mappings.  Returns MISSING when any step does
    # not resolve.
    def fetch_path(node, path)
      path.reduce(node) do |current, key|
        return MISSING unless current.is_a?(Hash)

        current.fetch(key, MISSING)
      end
    end

    # Set the value at a path whose parent must already be a mapping.
    # Returns false when the path cannot be reached.
    def assign_path(node, path, value)
      return false if path.empty?

      parent = fetch_path(node, path[0...-1])
      return false unless parent.is_a?(Hash)

      parent[path[-1]] = value
      true
    end

    # Deep copy of +node+ with the given paths removed; used to
    # compare everything the sign-off does not authorize.
    def prune(node, paths)
      copy = deep_dup(node)
      paths.each do |path|
        next if path.empty?

        parent = fetch_path(copy, path[0...-1])
        parent.delete(path[-1]) if parent.is_a?(Hash)
      end
      copy
    end
  end
end
