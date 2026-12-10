# frozen_string_literal: true

module ShiftCheck
	# Loads a reconciliation case directory.
	#
	# Conventional layout (all data files are JSON except actions/receipts which
	# are JSONL):
	#   case.json        manifest, optional naive draft fills
	#   configs.json      registration config originals with stable identities
	#   shifts.json       shift/fiber lineage with parent links and batches
	#   gaps.json         missing creation credentials and allowed candidates
	#   actions.jsonl     the real ordered action log replayed in Ruby Fibers
	#   receipts.jsonl    partial read receipts with projection specs
	#   corrections.json  approved single-credential corrections
	#   batches.json      batch grouping used by the verification cache
	class Case
		attr_reader :dir, :manifest, :configs, :shifts, :gaps, :actions,
			:receipts, :corrections, :batches

		def self.load(dir)
			new(dir).load!
		end

		def initialize(dir)
			@dir = File.expand_path(dir)
			@manifest = JsonIO.read_json(File.join(@dir, "case.json")) || {}
			file_map = @manifest["files"] || {}
			@configs = read_list(file_map["configs"] || "configs.json")
			@shifts = read_list(file_map["shifts"] || "shifts.json")
			@gaps = read_list(file_map["gaps"] || "gaps.json")
			@actions = JsonIO.read_jsonl(File.join(@dir, file_map["actions"] || "actions.jsonl"))
			@receipts = JsonIO.read_jsonl(File.join(@dir, file_map["receipts"] || "receipts.jsonl"))
			@corrections = read_list(file_map["corrections"] || "corrections.json")
			@batches = read_list(file_map["batches"] || "batches.json")
		end

		def load!
			validate!
			self
		end

		def id
			@manifest["id"] || File.basename(@dir)
		end

		def case_digest
			Canonical.digest(canonical_payload)
		end

		def canonical_payload
			{
				"schema" => "shift-check/case@1",
				"manifest" => @manifest,
				"configs" => @configs,
				"shifts" => @shifts,
				"gaps" => @gaps,
				"actions" => @actions,
				"receipts" => @receipts,
				"corrections" => @corrections,
				"batches" => @batches
			}
		end

		def config(config_id)
			@configs.find { |item| item["id"] == config_id }
		end

		def shift(shift_id)
			@shifts.find { |item| item["id"] == shift_id }
		end

		def gap(slot)
			@gaps.find { |item| item["slot"] == slot }
		end

		def batch(batch_id)
			@batches.find { |item| item["id"] == batch_id }
		end

		def correction(correction_id)
			@corrections.find { |item| item["id"] == correction_id }
		end

		def actions_for_batch(batch_id)
			@actions.select { |action| action["batch"] == batch_id }
		end

		def shifts_for_batch(batch_id)
			@shifts.select { |item| item["batch"] == batch_id }
				.sort_by { |item| [item["order"].to_i, item["id"].to_s] }
		end

		def root_shift(batch_id)
			shifts_for_batch(batch_id).find { |item| item["parent"].nil? }
		end

		def gaps_for_batch(batch_id)
			@gaps.select { |gap_item| gap_item["batch"] == batch_id }
		end

		def receipts_for_batch(batch_id)
			@receipts.select { |receipt| receipt["batch"] == batch_id }
		end

		def batch_order
			(@manifest["batch_order"] || @batches.map { |item| item["id"] }).reject(&:nil?)
		end

		# Fingerprint of everything that can influence one batch's adjudication
		# under a layer. Corrections are included only when they touch the batch,
		# so an unrelated batch stays cache-valid across correction layers.
		def batch_fingerprint(batch_id, layer_key)
			Canonical.digest(
				"batch" => batch(batch_id),
				"shifts" => shifts_for_batch(batch_id),
				"gaps" => gaps_for_batch(batch_id),
				"actions" => actions_for_batch(batch_id),
				"receipts" => receipts_for_batch(batch_id),
				"corrections" => corrections_in_scope(batch_id, layer_key)
			)[0, 12]
		end

		def corrections_in_scope(batch_id, layer_key)
			return [] if layer_key == "original"

			correction_id = layer_key.sub(/\Arevision-/, "")
			correction = correction(correction_id)
			return [] unless correction

			target_slots = correction["targets"].map { |target| target["slot"] }
			return [correction] if gaps_for_batch(batch_id).any? { |gap_item| target_slots.include?(gap_item["slot"]) }

			[]
		end

		def layer_key_for(layer)
			return "original" if layer == "original"

			raise CaseError, "layer must be 'original' or 'revision:CORRECTION_ID', got #{layer.inspect}" unless layer.start_with?("revision:")

			correction_id = layer.split(":", 2).last
			raise CaseError, "unknown correction #{correction_id.inspect}" unless correction(correction_id)

			"revision-#{correction_id}"
		end

		private

		def read_list(relative_path)
			path = File.join(@dir, relative_path)
			value = JsonIO.read_json(path)
			value.nil? ? [] : value
		end

		def validate!
			errors = []

			validate_unique_ids(errors)
			validate_shifts_and_batches(errors)
			validate_actions(errors)
			validate_receipts(errors)
			validate_gaps(errors)
			validate_corrections(errors)

			raise CaseError, "case #{@dir} is invalid:\n- #{errors.join("\n- ")}" unless errors.empty?
		end

		def validate_unique_ids(errors)
			check_unique(errors, @configs, "id", "config")
			check_unique(errors, @shifts, "id", "shift")
			check_unique(errors, @gaps, "slot", "gap slot")
			check_unique(errors, @batches, "id", "batch")
			check_unique(errors, @corrections, "id", "correction")
			check_unique(errors, @receipts, "id", "receipt")
			check_unique(errors, @actions, "action_id", "action")
			seqs = @actions.map { |action| action["seq"] }
			errors << "action seq values must be unique" if seqs.uniq.size != seqs.size
		end

		def check_unique(errors, records, key, label)
			values = records.map { |record| record[key] }
			duplicates = values.group_by { |value| value }.select { |_value, items| items.size > 1 }.keys
			errors << "duplicate #{label} #{key}: #{duplicates.join(", ")}" unless duplicates.empty?
		end

		def validate_shifts_and_batches(errors)
			@shifts.each do |shift_item|
				if shift_item["parent"] && shift(shift_item["parent"]).nil?
					errors << "shift #{shift_item["id"]} references unknown parent #{shift_item["parent"]}"
				end
				errors << "shift #{shift_item["id"]} references unknown batch #{shift_item["batch"]}" unless batch(shift_item["batch"])
				if shift_item["parent"] && shift(shift_item["parent"]) &&
					shift(shift_item["parent"])["batch"] != shift_item["batch"]
					errors << "shift #{shift_item["id"]} crosses batch boundary from parent #{shift_item["parent"]}"
				end
			end

			@batches.each do |batch_item|
				roots = @shifts.select { |shift_item| shift_item["batch"] == batch_item["id"] && shift_item["parent"].nil? }
				errors << "batch #{batch_item["id"]} must have exactly one root shift, found #{roots.size}" unless roots.size == 1
			end
		end

		def validate_actions(errors)
			@actions.each do |action|
				errors << "action seq #{action["seq"]} references unknown shift #{action["shift"]}" unless shift(action["shift"])
				errors << "action seq #{action["seq"]} references unknown batch #{action["batch"]}" unless batch(action["batch"])
				case action["type"]
				when "handover"
					errors << "handover seq #{action["seq"]} from #{action["from"]} does not match shift #{action["shift"]}" unless action["from"] == action["shift"]
					errors << "handover seq #{action["seq"]} targets unknown shift #{action["to"]}" unless shift(action["to"])
				when "creation"
					gap_item = gap(action["slot"])
					errors << "creation seq #{action["seq"]} references unknown slot #{action["slot"]}" unless gap_item
					if gap_item && gap_item["batch"] != action["batch"]
						errors << "creation seq #{action["seq"]} slot #{action["slot"]} belongs to another batch"
					end
				when "read"
					receipt = @receipts.find { |item| item["id"] == action["receipt"] }
					errors << "read seq #{action["seq"]} references unknown receipt #{action["receipt"]}" unless receipt
					if receipt && receipt["action_seq"] != action["seq"]
						errors << "receipt #{receipt["id"]} action_seq #{receipt["action_seq"]} does not match read action seq #{action["seq"]}"
					end
				when "seed_credential"
					# A missing config is an allowed dead-end candidate in the
					# conflict fixture; replay records it as unresolved instead
					# of rejecting the case at load time.
				when "share_nested"
					errors << "share_nested seq #{action["seq"]} needs a path array" unless action["path"].is_a?(Array)
				else
					errors << "action seq #{action["seq"]} has unknown type #{action["type"].inspect}"
				end
			end
		end

		def validate_receipts(errors)
			@receipts.each do |receipt|
				errors << "receipt #{receipt["id"]} has no reads projections" if receipt["reads"].nil? || receipt["reads"].empty?
				receipt["reads"].each do |projection|
					unless %w[slot fiber config].include?(projection["source"])
						errors << "receipt #{receipt["id"]} projection has unknown source #{projection["source"].inspect}"
					end
					if projection["source"] == "slot" && gap(projection["slot"]).nil?
						errors << "receipt #{receipt["id"]} projection references unknown slot #{projection["slot"]}"
					end
				end
			end
		end

		def validate_gaps(errors)
			@gaps.each do |gap_item|
				errors << "gap #{gap_item["slot"]} references unknown shift #{gap_item["shift"]}" unless shift(gap_item["shift"])
				errors << "gap #{gap_item["slot"]} references unknown batch #{gap_item["batch"]}" unless batch(gap_item["batch"])
				errors << "gap #{gap_item["slot"]} has no candidates" if gap_item["candidates"].nil? || gap_item["candidates"].empty?
				gap_item["candidates"].each do |candidate|
					case candidate["kind"]
					when "inherit"
						errors << "gap #{gap_item["slot"]} candidate #{candidate["key"]} references unknown shift" unless shift(candidate["shift"])
					when "config"
						# Missing config originals are deliberately replayable
						# dead-ends and are reported by the reconciler.
					else
						errors << "gap #{gap_item["slot"]} candidate #{candidate["key"]} has unknown kind #{candidate["kind"].inspect}"
					end
				end
			end
		end

		def validate_corrections(errors)
			@corrections.each do |correction|
				targets = correction["targets"] || []
				if targets.size != 1
					errors << "correction #{correction["id"]} must approve exactly one creation credential, found #{targets.size} targets"
					next
				end
				target = targets.first
				gap_item = gap(target["slot"])
				errors << "correction #{correction["id"]} targets unknown slot #{target["slot"]}" unless gap_item
				choice_key = correction.dig("choice", "candidate_key")
				if gap_item && gap_item["candidates"].none? { |candidate| candidate["key"] == choice_key }
					errors << "correction #{correction["id"]} choice #{choice_key} is not an allowed candidate of slot #{target["slot"]}"
				end
			end
		end
	end
end
