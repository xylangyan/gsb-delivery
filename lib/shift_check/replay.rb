# frozen_string_literal: true

require "fiber"
require "fiber/storage"

module ShiftCheck
	# Executes one complete candidate assignment over one batch's action log
	# using real Ruby Fibers and Fiber storage.
	#
	# Shift fibers mirror the handover lineage: a root shift runs inside a fresh
	# fiber seeded with an empty storage hash; every `handover` action creates
	# the child shift fiber *inside* the parent fiber, so Ruby's native
	# inheritance (a shallow top-level copy with nested objects shared by
	# reference) reproduces the old collector's shift-record semantics.
	#
	# Every read projection is evaluated in this same execution round and the
	# captured values plus object-identity provenance are returned for the
	# reconciler to compare against the observed receipts. Candidate choices are
	# never evaluated on paper here: an assignment is only accepted after this
	# real replay matches.
	class Replay
		attr_reader :case_bundle, :batch_id, :assignment, :round_index, :run_id

		def initialize(case_bundle, batch_id, assignment, round_index: 0, run_id: nil)
			@case_bundle = case_bundle
			@batch_id = batch_id
			@assignment = assignment.dup
			@round_index = round_index
			@run_id = run_id
		end

		def execute
			world = World.new(case_bundle, assignment)
			root = case_bundle.root_shift(batch_id)
			raise ReplayError, "batch #{batch_id} has no root shift" unless root

			execute_shift(root, world, root: true)
			world.result(batch_id: batch_id, round_index: round_index, run_id: run_id, assignment: assignment)
		end

		private

		def execute_shift(shift_item, world, root:)
			world.stats[:fibers_created] += 1
			fiber = if root
				Fiber.new(storage: {}) { run_shift_body(shift_item, world) }
			else
				Fiber.new { run_shift_body(shift_item, world) }
			end
			fiber.resume
		end

		def run_shift_body(shift_item, world)
			world.current_shift = shift_item["id"]
			actions = case_bundle.actions_for_batch(batch_id)
				.select { |action| action["shift"] == shift_item["id"] }
				.sort_by { |action| action["seq"] }

			actions.each do |action|
				world.record_action(action)
				dispatch(action, world)
			end
		end

		def dispatch(action, world)
			case action["type"]
			when "seed_credential"
				seed_credential(action, world)
			when "handover"
				child = case_bundle.shift(action["to"])
				raise ReplayError, "handover seq #{action["seq"]} targets unknown shift #{action["to"]}" unless child

				execute_shift(child, world, root: false)
			when "creation"
				creation(action, world)
			when "share_nested"
				share_nested(action, world)
			when "read"
				read_receipt(action, world)
			else
				raise ReplayError, "unknown action type #{action["type"].inspect} at seq #{action["seq"]}"
			end
		end

		def seed_credential(action, world)
			config = case_bundle.config(action["config"])
			storage_key = "credential_#{action["credential"]}"
			if config.nil?
				world.unresolved << unresolved_event(
					action, "config_original_missing",
					"seed_credential 需要登记配置原件 #{action["config"]}，案卷中不存在"
				)
				return
			end

			record = config["values"].dup
			record["credential_id"] = action["credential"]
			world.tag(record, config["identity"])
			Fiber[storage_key.to_sym] = record
			world.credentials[action["credential"]] = record
		end

		def creation(action, world)
			slot = action["slot"]
			gap_item = case_bundle.gap(slot)
			raise ReplayError, "creation seq #{action["seq"]} references unknown slot #{slot}" unless gap_item

			candidate_key = assignment[slot]
			candidate = gap_item["candidates"].find { |item| item["key"] == candidate_key }
			raise ReplayError, "assignment for slot #{slot} uses unknown candidate #{candidate_key.inspect}" unless candidate

			record, error = resolve_candidate(candidate, action, world)
			if record.nil?
				world.unresolved << error
				return
			end

			Fiber[:"slot_#{slot}"] = record
			world.bindings[slot] = record
			world.tables[action["table"]] = {
				"creation" => action["creation"],
				"slot" => slot,
				"seq" => action["seq"]
			}
		end

		def resolve_candidate(candidate, action, world)
			case candidate["kind"]
			when "config"
				config = case_bundle.config(candidate["config"])
				if config.nil?
					return [nil, unresolved_event(
						action, "config_original_missing",
						"候选 #{candidate["key"]} 要求登记配置原件 #{candidate["config"]}，但原件库中已无该配置"
					)]
				end

				[config["values"], nil]
			when "inherit"
				storage_key = candidate["storage_key"] ||
					(candidate["credential"] ? "credential_#{candidate["credential"]}" : "slot_#{candidate["slot"]}")
				record = Fiber[storage_key.to_sym]
				if record.nil?
					return [nil, unresolved_event(
						action, "inherited_record_missing",
						"候选 #{candidate["key"]} 要求继承 #{candidate["shift"]} 当班记录的 #{storage_key}，但交接时该纤程 storage 中不存在此键"
					)]
				end

				[record, nil]
			else
				raise ReplayError, "unknown candidate kind #{candidate["kind"].inspect}"
			end
		end

		def share_nested(action, world)
			target_key = action["target_key"]
			target = Fiber[target_key.to_sym]
			config = case_bundle.config(action["source_config"])

			if target.nil?
				world.unresolved << unresolved_event(
					action, "share_target_missing",
					"share_nested seq #{action["seq"]} 的目标纤程键 #{target_key} 不存在"
				)
				return
			end
			if config.nil?
				world.unresolved << unresolved_event(
					action, "config_original_missing",
					"share_nested seq #{action["seq"]} 的来源配置 #{action["source_config"]} 不存在"
				)
				return
			end

			replacement = Tree.dig(config["values"], action["path"])
			Tree.set_path!(target, action["path"], replacement)
			world.shared_refs << {
				"seq" => action["seq"],
				"action_id" => action["action_id"],
				"target_key" => target_key,
				"path" => action["path"],
				"source_config" => config["id"],
				"source_identity" => config["identity"]
			}
		end

		def read_receipt(action, world)
			receipt = case_bundle.receipts.find { |item| item["id"] == action["receipt"] }
			raise ReplayError, "read action seq #{action["seq"]} references unknown receipt #{action["receipt"]}" unless receipt

			flat = {}
			identities = {}
			receipt["reads"].each do |projection|
				record = projection_root(projection, world)
				path = projection["path"]
				value = record.nil? ? nil : Tree.dig(record, path)
				flat[path] = value
				identities[path] = identity_for(record, path, world)
			end

			world.reads[receipt["id"]] = {
				"seq" => action["seq"],
				"shift" => action["shift"],
				"flat" => flat,
				"identities" => identities
			}
		end

		def projection_root(projection, world)
			case projection["source"]
			when "slot"
				world.bindings[projection["slot"]] || Fiber[:"slot_#{projection["slot"]}"]
			when "fiber"
				Fiber[projection["key"].to_sym]
			when "config"
				config = case_bundle.config(projection["config"])
				config&.dig("values")
			else
				raise ReplayError, "unknown projection source #{projection["source"].inspect}"
			end
		end

		def identity_for(record, path, world)
			return nil unless record.is_a?(Hash)

			container = if path.size <= 1
				record
			else
				Tree.dig(record, path[0...-1])
			end
			return nil unless container.is_a?(Hash)

			world.provenance[container.object_id]
		end

		def unresolved_event(action, reason, message)
			{
				"stage" => action["type"],
				"seq" => action["seq"],
				"action_id" => action["action_id"],
				"shift" => action["shift"],
				"batch" => batch_id,
				"reason" => reason,
				"message" => message
			}
		end

		# Mutable per-round world. All state is local to one replay round so that
		# assignment rounds and review orders can never leak into each other.
		class World
			attr_reader :case_bundle, :assignment, :stats, :provenance,
				:bindings, :credentials, :tables, :reads, :unresolved, :shared_refs
			attr_accessor :current_shift

			def initialize(case_bundle, assignment)
				@case_bundle = case_bundle
				@assignment = assignment
				@stats = {
					actions_executed: 0,
					fibers_created: 0,
					action_ids: [],
					seq_first: nil,
					seq_last: nil
				}
				@provenance = {}
				@bindings = {}
				@credentials = {}
				@tables = {}
				@reads = {}
				@unresolved = []
				@shared_refs = []
				@current_shift = nil

				case_bundle.configs.each do |config|
					tag(config["values"], config["identity"])
					tag_nested(config["values"], config["identity"])
				end
			end

			def tag(object, identity)
				@provenance[object.object_id] = identity if object.is_a?(Hash)
			end

			def record_action(action)
				@stats[:actions_executed] += 1
				@stats[:action_ids] << action["action_id"]
				seq = action["seq"]
				@stats[:seq_first] = seq if @stats[:seq_first].nil? || seq < @stats[:seq_first]
				@stats[:seq_last] = seq if @stats[:seq_last].nil? || seq > @stats[:seq_last]
			end

			def result(batch_id:, round_index:, run_id:, assignment:)
				{
					"batch_id" => batch_id,
					"run_id" => run_id,
					"round_index" => round_index,
					"assignment" => assignment,
					"assignment_digest" => Canonical.short_digest(assignment, 12),
					"stats" => @stats.transform_keys(&:to_s),
					"reads" => @reads,
					"unresolved" => @unresolved,
					"shared_refs" => @shared_refs
				}
			end

			private

			def tag_nested(hash, identity)
				hash.each_value do |value|
					next unless value.is_a?(Hash)

					tag(value, identity)
					tag_nested(value, identity)
				end
			end
		end
	end
end
