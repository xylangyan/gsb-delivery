# frozen_string_literal: true

module Ridgepole
  module Handover
    # Deterministic JSON serialization used for manifest digests and ledger
    # integrity. Keys sort, symbols stringify and dates use ISO-8601.
    module Canonical
      module_function

      def normalize(value)
        case value
        when Hash
          value.each_with_object({}) do |(key, item), hash|
            flattened = normalize(item)
            hash[key.to_s] = flattened
          end.sort.to_h
        when Array
          value.map { |item| normalize(item) }
        when DateTime, Date
          value.strftime('%Y-%m-%d')
        when Time
          value.utc.strftime('%Y-%m-%dT%H:%M:%SZ')
        when Symbol
          value.to_s
        when Float
          value
        else
          value
        end
      end

      def dump(value)
        JSON.generate(normalize(value))
      end

      def digest(value)
        Digest::SHA256.hexdigest(dump(value))
      end
    end
  end
end
