# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2025, by Samuel Williams.

require "fiber/storage"

describe Fiber::Storage::Snapshot do
	it "preserves shared nested tables while isolating in-flight records" do
		Fiber.new do
			# The operator's table: one nested units table shared by two usages.
			units = {length: "m", weight: "kg"}
			Fiber.current.storage = {permissions: {read: units, audit: units}}

			committed = []

			record_a = Fiber.new do
				Fiber::Storage.scoped do
					# Suspend, waiting for the callback:
					Fiber.yield(:suspended)

					# The sub-callback modifies the record's temporary table:
					Fiber.new do
						Fiber[:permissions][:read][:length] = "cm"
					end.resume

					committed << {
						record: :a,
						version: Fiber::Storage.version,
						read: Fiber[:permissions][:read].dup,
						audit: Fiber[:permissions][:audit].dup,
					}
				end
			end

			record_a.resume # => :suspended

			# The operator swaps in a new table:
			replacement = {length: "ft", weight: "lb"}
			Fiber.current.storage = {permissions: {read: replacement, audit: replacement}}

			record_b = Fiber.new do
				Fiber::Storage.scoped do
					# Modifications only apply to this record's own units:
					Fiber[:permissions][:read][:weight] = "oz"

					committed << {
						record: :b,
						version: Fiber::Storage.version,
						read: Fiber[:permissions][:read].dup,
						audit: Fiber[:permissions][:audit].dup,
					}
				end
			end

			record_b.resume
			record_a.resume

			a = committed.find {|row| row[:record] == :a}
			b = committed.find {|row| row[:record] == :b}

			# A kept its start-time options, and the sub-callback's modification
			# is visible to both usages of the shared units table:
			expect(a[:read]).to be == {length: "cm", weight: "kg"}
			expect(a[:audit]).to be == {length: "cm", weight: "kg"}

			# B used the new table, and its modification only touched B's units:
			expect(b[:read]).to be == {length: "ft", weight: "oz"}
			expect(b[:audit]).to be == {length: "ft", weight: "oz"}

			# The operator's tables were not polluted:
			expect(units).to be == {length: "m", weight: "kg"}
			expect(replacement).to be == {length: "ft", weight: "lb"}

			# Each record committed with its own version:
			expect(a[:version]).not_to be == b[:version]
		end.resume
	end

	it "rolls back only the cancelled wait's temporary options" do
		Fiber.new do
			units = {length: "m"}
			Fiber.current.storage = {permissions: {read: units, audit: units}}

			cancelled = Class.new(StandardError)
			committed = []
			rolled_back = false

			record_a = Fiber.new do
				Fiber::Storage.scoped do
					Fiber.yield(:suspended)

					Fiber.new do
						Fiber[:permissions][:read][:length] = "cm"
					end.resume

					committed << {
						record: :a,
						version: Fiber::Storage.version,
						read: Fiber[:permissions][:read].dup,
					}
				end
			end

			record_a.resume # => :suspended

			record_b = Fiber.new do
				Fiber::Storage.scoped do
					# An old waiting step with explicitly requested temporary options:
					waiter = Fiber.new do
						begin
							Fiber::Storage.with(permissions: {read: {length: "yd"}, audit: {length: "yd"}}) do
								Fiber.yield(:waiting)

								committed << {
									record: :wait,
									version: Fiber::Storage.version,
									read: Fiber[:permissions][:read].dup,
								}
							end
						rescue cancelled
							# The cancellation reclaimed only the wait's own options:
							rolled_back = Fiber[:permissions][:read] == {length: "m"}
						end
					end

					waiter.resume # => :waiting

					# Cancel the stale wait while A is still suspended:
					waiter.raise(cancelled)

					# Another valid task of B continues with B's table:
					Fiber.new do
						committed << {
							record: :b_task,
							version: Fiber::Storage.version,
							read: Fiber[:permissions][:read].dup,
						}
					end.resume

					committed << {
						record: :b,
						version: Fiber::Storage.version,
						read: Fiber[:permissions][:read].dup,
					}
				end
			end

			record_b.resume
			record_a.resume

			# The cancelled wait never committed a row:
			expect(committed.map {|row| row[:record]}).to be == [:b_task, :b, :a]

			# The cancellation reclaimed only the wait's temporary options:
			expect(rolled_back).to be == true

			# B's valid task continued with B's own table and version:
			b_task = committed.find {|row| row[:record] == :b_task}
			b = committed.find {|row| row[:record] == :b}
			expect(b_task[:read]).to be == {length: "m"}
			expect(b_task[:version]).to be == b[:version]

			# A's callback was not rolled back by B's cancellation:
			a = committed.find {|row| row[:record] == :a}
			expect(a[:read]).to be == {length: "cm"}
			expect(a[:version]).not_to be == b[:version]

			# The operator's table was not polluted:
			expect(units).to be == {length: "m"}
		end.resume
	end

	it "distinguishes committed rows by the version in use" do
		Fiber.new do
			Fiber.current.storage = {options: {units: "m"}}

			committed = []

			Fiber::Storage.scoped do
				committed << {version: Fiber::Storage.version, units: Fiber[:options][:units]}

				Fiber::Storage.with(options: {units: "cm"}) do
					committed << {version: Fiber::Storage.version, units: Fiber[:options][:units]}
				end

				committed << {version: Fiber::Storage.version, units: Fiber[:options][:units]}
			end

			# Rows committed outside the temporary override used the original
			# start version; the row committed inside used the temporary version:
			expect(committed[0][:units]).to be == "m"
			expect(committed[1][:units]).to be == "cm"
			expect(committed[2][:units]).to be == "m"

			expect(committed[0][:version]).to be == committed[2][:version]
			expect(committed[1][:version]).not_to be == committed[0][:version]
		end.resume
	end

	it "restores the previous storage when reusing the current fiber" do
		Fiber.new do
			Fiber.current.storage = {options: {units: "m"}}

			expect(Fiber::Storage.version).to be == nil

			Fiber::Storage.scoped do
				Fiber[:options][:units] = "cm"
				expect(Fiber[:options][:units]).to be == "cm"
			end

			# The temporary table does not pollute later records on the same fiber:
			expect(Fiber[:options][:units]).to be == "m"

			Fiber::Storage.scoped do
				expect(Fiber[:options][:units]).to be == "m"
			end
		end.resume
	end

	it "preserves aliasing of shared nested structures" do
		units = {length: "m"}
		source = {permissions: {read: units, audit: units}}

		snapshot = Fiber::Storage::Snapshot.new(source)

		# Shared references remain shared within the snapshot:
		expect(snapshot[:permissions][:read].equal?(snapshot[:permissions][:audit])).to be == true

		# ...but are isolated from the source:
		expect(snapshot[:permissions][:read].equal?(units)).to be == false
	end
end
