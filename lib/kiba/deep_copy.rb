module Kiba
  # Deeply duplicates mutable values while preserving object identity
  # relationships inside a single copy pass: the same object reached from
  # several places is copied once, so genuine sharing stays visible in the
  # copy. Classes, modules, procs, symbols, numerics and other immutable or
  # non-duplicable values are preserved by reference.
  module DeepCopy
    extend self

    def copy(value, copied = {})
      # frozen values are immutable, so sharing them keeps both safety
      # and object identity (e.g. frozen option hashes stay the same table)
      return value if value.frozen?
      # a receipt is a run-time service object, never option data
      return value if defined?(Kiba::Receipt) && value.is_a?(Kiba::Receipt)
      case value
      when Hash
        identity_copy(value, copied) do
          duplicate = value.each_with_object({}) do |(key, item), result|
            result[copy(key, copied)] = copy(item, copied)
          end
          reflag_keyword_hash(value, duplicate)
        end
      when Array
        identity_copy(value, copied) { value.map { |item| copy(item, copied) } }
      when Proc, Method, Class, Module, Symbol, Numeric, nil, true, false
        value
      else
        if value.frozen? || !value.respond_to?(:dup)
          value
        else
          identity_copy(value, copied) do
            duplicate = value.dup
            value.instance_variables.each do |ivar|
              duplicate.instance_variable_set(
                ivar, copy(value.instance_variable_get(ivar), copied)
              )
            end
            duplicate
          end
        end
      end
    end

    private

    def identity_copy(value, copied)
      copied[value.object_id] ||= yield
    end

    def keyword_hash?(value)
      Hash.respond_to?(:ruby2_keywords_hash?) &&
        Hash.ruby2_keywords_hash?(value)
    end

    def reflag_keyword_hash(original, duplicate)
      return duplicate unless keyword_hash?(original)
      if Hash.respond_to?(:ruby2_keywords_hash)
        Hash.ruby2_keywords_hash(duplicate)
      else
        duplicate.send(:ruby2_keywords)
        duplicate
      end
    end
  end
end
