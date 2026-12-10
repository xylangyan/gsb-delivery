# frozen_string_literal: true

require "json"
require "digest"

module ShiftCheck
	# Deterministic JSON canonicalization used for case fingerprints, assignment
	# digests and cache keys. Hash keys are normalized to strings and sorted so
	# that logically identical payloads always hash identically.
	module Canonical
		module_function

		def normalize(value)
			case value
			when Hash
				value.keys.sort_by(&:to_s).each_with_object({}) do |key, output|
					output[key.to_s] = normalize(value[key])
				end
			when Array
				value.map { |item| normalize(item) }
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

		def short_digest(value, length = 12)
			digest(value)[0, length]
		end
	end
end
