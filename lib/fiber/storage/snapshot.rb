# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2025, by Samuel Williams.

class Fiber
	module Storage
		# A versioned snapshot of fiber storage, used to isolate concurrent
		# operations from each other.
		#
		# The snapshot is a deep copy of the source storage: nested hashes and
		# arrays are copied, so modifications made by one operation do not leak
		# back into the source (or into other operations). References that were
		# shared within the source remain shared within the snapshot, so aliased
		# structures stay consistent with each other.
		class Snapshot < Hash
			@sequence = 0
			@mutex = Mutex.new

			# Allocate the next version number.
			def self.next_version
				@mutex.synchronize do
					@sequence += 1
				end
			end

			# The version of this snapshot. Every snapshot, including temporary
			# overrides, has a distinct version, which can be used to identify
			# which version of the storage was used for a given operation.
			attr_reader :version

			# Create a snapshot of the given storage.
			#
			# @parameter source [Hash | Nil] The storage to copy.
			# @parameter version [Integer] The version to assign to the snapshot.
			def initialize(source = nil, version: Snapshot.next_version)
				@version = version

				super()

				if source
					cache = {}.compare_by_identity

					source.each do |key, value|
						self[key] = Snapshot.copy_value(value, cache)
					end
				end
			end

			# Copy a value, duplicating nested hashes and arrays. Shared
			# references are preserved: if the same object appears multiple
			# times, all occurrences refer to the same copy.
			def self.copy_value(value, cache)
				case value
				when Hash
					unless copy = cache[value]
						copy = cache[value] = {}

						value.each do |key, item|
							copy[key] = copy_value(item, cache)
						end
					end

					copy
				when Array
					unless copy = cache[value]
						copy = cache[value] = []

						value.each do |item|
							copy << copy_value(item, cache)
						end
					end

					copy
				else
					value
				end
			end
		end

		# Execute the block with a snapshot of the given storage (by default, the
		# current fiber's storage). The current fiber may be a newly created
		# fiber or an existing one being reused; either way, the previous
		# storage is restored when the block exits, so the temporary snapshot
		# cannot pollute subsequent operations.
		#
		# Child fibers created within the block inherit the snapshot as usual.
		#
		# @parameter storage [Hash] The storage to snapshot.
		# @yields {|snapshot| ...} The snapshot in use.
		# @returns The result of the block.
		def self.scoped(storage = Fiber.current.storage)
			fiber = Fiber.current
			previous = fiber.storage

			snapshot = Snapshot.new(storage)
			fiber.storage = snapshot

			begin
				yield snapshot
			ensure
				fiber.storage = previous
			end
		end

		# Execute the block with temporary overrides applied to the current
		# fiber's storage. The overrides are confined to the block: when the
		# block exits, is cancelled, or raises, only the temporary options are
		# rolled back and the previous storage is restored untouched.
		#
		# @parameter overrides [Hash] The options to merge into the storage.
		# @yields {|snapshot| ...} The temporary snapshot in use.
		# @returns The result of the block.
		def self.with(overrides)
			scoped(Fiber.current.storage.merge(overrides)) do |snapshot|
				yield snapshot
			end
		end

		# The version of the current fiber's storage, if it is a snapshot.
		#
		# @returns [Integer | Nil] The version, or nil if the storage is a plain
		# hash that was not installed by {.scoped} or {.with}.
		def self.version
			storage = Fiber.current.storage

			if storage.is_a?(Snapshot)
				storage.version
			end
		end
	end
end
