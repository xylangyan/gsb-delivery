# frozen_string_literal: true

module ShiftCheck
	# Adjudicates one batch (one self-contained fiber lineage / verification
	# unit). It enumerates every complete candidate assignment for the batch's
	# missing credential slots, runs a real Fiber replay per assignment, and
	# classifies the verified explanations into:
	#
	#   * credential_decisions / formal_rows — choices invariant across every
	#     replay-verified complete explanation;
	#   * witnesses — two (or all) complete, mutually compatible verified
	#     explanations when a choice remains genuinely ambiguous;
	#   * conflicts — the resisting receipt plus the earliest action/history
	#     point at which no legal continuation remains, when no assignment
	#     survives the same-round read verification.
	class BatchReconciler
		def initialize(case_bundle, batch_id, pins: {}, run_id: nil, layer_key: "original")
			@case = case_bundle
			@batch_id = batch_id
			@pins = pins.transform_keys(&:to_s)
			@run_id = run_id
			@layer_key = layer_key
		end

		def call
			slots = @case.gaps_for_batch(@batch_id)
			assignments = enumerate_assignments(slots)
			raw_rounds = assignments.each_with_index.map do |assignment, index|
				Replay.new(
					@case, @batch_id, assignment,
					round_index: index, run_id: @run_id
				).execute
			end
			rounds = raw_rounds.map { |replay| build_round_view(replay) }
			verified = rounds.select { |round| round["ok"] }

			{
				"schema" => "shift-check/batch-result@1",
				"batch_id" => @batch_id,
				"batch_title" => @case.batch(@batch_id)&.dig("title"),
				"layer_key" => @layer_key,
				"run_id" => @run_id,
				"fingerprint" => @case.batch_fingerprint(@batch_id, @layer_key),
				"execution" => "live",
				"slots" => slots.map { |slot| slot["slot"] },
				"pins" => @pins,
				"rounds_total" => rounds.size,
				"rounds_verified" => verified.size,
				"rounds" => rounds,
				"formal_rows" => build_formal_rows(slots, verified),
				"credential_decisions" => build_decisions(slots, verified),
				"witnesses" => build_witnesses(slots, verified),
				"conflicts" => build_conflicts(rounds),
				"trap_analysis" => build_trap_analysis(rounds, verified),
				"stats_totals" => aggregate_stats(rounds)
			}
		end

		private

		def enumerate_assignments(slots)
			fixed = slots.each_with_object({}) do |slot, output|
				output[slot["slot"]] = @pins[slot["slot"]] if @pins.key?(slot["slot"])
			end
			free = slots.reject { |slot| fixed.key?(slot["slot"]) }

			combinations = [{}]
			free.each do |slot|
				keys = slot["candidates"].map { |candidate| candidate["key"] }
				combinations = combinations.flat_map do |base|
					keys.map { |key| base.merge(slot["slot"] => key) }
				end
			end
			combinations.map { |assignment| fixed.merge(assignment) }
		end

		def build_round_view(replay)
			checks = @case.receipts_for_batch(@batch_id).map { |receipt| verify_receipt(receipt, replay) }
			ok = replay["unresolved"].empty? && checks.all? { |check| check["ok"] }
			{
				"round_index" => replay["round_index"],
				"run_id" => replay["run_id"],
				"assignment" => replay["assignment"],
				"assignment_digest" => replay["assignment_digest"],
				"ok" => ok,
				"stats" => replay["stats"],
				"unresolved" => replay["unresolved"],
				"shared_refs" => replay["shared_refs"],
				"receipt_checks" => checks
			}
		end

		def verify_receipt(receipt, replay)
			read = replay["reads"][receipt["id"]]
			value_mismatches = []
			identity_mismatches = []
			fill_entries = []
			captured_entries = []

			if read.nil?
				value_mismatches << {
					"path" => [], "observed" => receipt["id"], "replayed" => nil,
					"detail" => "action log contains no read round for this receipt"
				}
			else
				receipt["reads"].each do |projection|
					path = projection["path"]
					captured_value = read["flat"][path]
					identity = read["identities"][path]
					captured_entries << {"path" => path, "value" => captured_value, "identity" => identity}
				end

				Tree.leaf_paths(receipt["observed"]).each do |path|
					observed_value = Tree.dig(receipt["observed"], path)
					captured_value = read["flat"][path]
					if observed_value.nil?
						fill_entries << {"path" => path, "value" => captured_value}
					elsif !Tree.deep_equal?(observed_value, captured_value)
						value_mismatches << {
							"path" => path,
							"observed" => observed_value,
							"replayed" => captured_value
						}
					end
				end

				(receipt["identity_at"] || {}).each do |dotted, expected_identity|
					path = dotted.split(".")
					actual_identity = read["identities"][path]
					if actual_identity != expected_identity
						identity_mismatches << {
							"path" => path,
							"expected" => expected_identity,
							"actual" => actual_identity
						}
					end
				end
			end

			{
				"receipt_id" => receipt["id"],
				"shift" => receipt["shift"],
				"action_seq" => receipt["action_seq"],
				"ok" => value_mismatches.empty? && identity_mismatches.empty?,
				"value_mismatches" => value_mismatches,
				"identity_mismatches" => identity_mismatches,
				"fills" => fill_entries,
				"captured" => captured_entries
			}
		end

		def choice_sets(slots, verified)
			slots.each_with_object({}) do |slot, output|
				output[slot["slot"]] = verified.map { |round| round["assignment"][slot["slot"]] }.uniq
			end
		end

		def confirmed_slots(slots, verified)
			sets = choice_sets(slots, verified)
			slots.select { |slot| sets[slot["slot"]].size == 1 }
		end

		def dependent_slots(receipt)
			receipt["reads"].map { |projection| projection["slot"] }.compact.uniq
		end

		def build_formal_rows(slots, verified)
			return [] if verified.empty?

			confirmed = confirmed_slots(slots, verified).map { |slot| slot["slot"] }
			rows = []
			@case.receipts_for_batch(@batch_id).each do |receipt|
				null_paths = Tree.leaf_paths(receipt["observed"]).select do |path|
					Tree.dig(receipt["observed"], path).nil?
				end
				next if null_paths.empty?

				dependents = dependent_slots(receipt)
				next unless dependents.all? { |slot| confirmed.include?(slot) }

				round = verified.first
				check = round["receipt_checks"].find { |item| item["receipt_id"] == receipt["id"] }
				completed = complete_tree(receipt, check)
				choice_trace = dependents.map do |slot_id|
					candidate = candidate_for(slot_id, round["assignment"][slot_id])
					{"slot" => slot_id, "choice" => candidate}
				end
				identity_trace = check["captured"].map do |entry|
					{"path" => entry["path"], "identity" => entry["identity"]}
				end
				rows << {
					"row_id" => "ROW-#{receipt["id"]}",
					"receipt" => receipt["id"],
					"title" => receipt["title"],
					"batch_id" => @batch_id,
					"shift" => receipt["shift"],
					"action_seq" => receipt["action_seq"],
					"table" => receipt["table"],
					"dependent_slots" => dependents,
					"choices" => choice_trace,
					"completed_values" => completed,
					"filled_paths" => null_paths,
					"identity_trace" => identity_trace,
					"evidence" => round_evidence(round)
				}
			end
			rows
		end

		def build_decisions(slots, verified)
			return [] if verified.empty?

			confirmed = confirmed_slots(slots, verified)
			confirmed.map do |slot|
				choice_key = choice_sets(slots, verified)[slot["slot"]].first
				round = verified.find { |item| item["assignment"][slot["slot"]] == choice_key }
				candidate = candidate_for(slot["slot"], choice_key)
				verified_by = @case.receipts_for_batch(@batch_id)
					.select { |receipt| dependent_slots(receipt).include?(slot["slot"]) }
					.map { |receipt| receipt["id"] }
				{
					"slot" => slot["slot"],
					"creation" => slot["creation"],
					"shift" => slot["shift"],
					"batch_id" => @batch_id,
					"table" => slot["table"],
					"status" => "confirmed",
					"choice_key" => choice_key,
					"candidate" => candidate,
					"verified_by_receipts" => verified_by,
					"evidence" => round_evidence(round)
				}
			end
		end

		def build_witnesses(slots, verified)
			sets = choice_sets(slots, verified)
			ambiguous = slots.select { |slot| sets[slot["slot"]].size > 1 }
			return [] if ambiguous.empty?

			verified.each_with_index.map do |round, index|
				completed_receipts = @case.receipts_for_batch(@batch_id).to_h do |receipt|
					check = round["receipt_checks"].find { |item| item["receipt_id"] == receipt["id"] }
					[receipt["id"], complete_tree(receipt, check)]
				end
				{
					"witness_id" => "W-#{@batch_id}-#{format("%02d", index + 1)}",
					"batch_id" => @batch_id,
					"witness_index" => index + 1,
					"complete_assignment" => round["assignment"],
					"assignment_digest" => round["assignment_digest"],
					"choices" => slots.map do |slot|
						candidate = candidate_for(slot["slot"], round["assignment"][slot["slot"]])
						{
							"slot" => slot["slot"],
							"choice_key" => candidate["key"],
							"kind" => candidate["kind"],
							"label" => candidate["label"],
							"ambiguous" => ambiguous.any? { |item| item["slot"] == slot["slot"] }
						}
					end,
					"completed_receipts" => completed_receipts,
					"differing_slots" => ambiguous.map { |slot| slot["slot"] },
					"shared_confirmed_slots" => slots.reject { |slot| ambiguous.include?(slot) }.map { |slot| slot["slot"] },
					"compatibility" => "两份见证基于同一份动作日志（digest #{@case.case_digest[0, 12]}）与同一批已读值；仅在未决凭据选择上不同，各自都是覆盖全部槽位与回执的完整解释。",
					"evidence" => round_evidence(round)
				}
			end
		end

		def build_conflicts(rounds)
			return [] if rounds.any? { |round| round["ok"] }

			all_unresolved = rounds.flat_map do |round|
				round["unresolved"].map { |event| event.merge("assignment" => round["assignment"], "assignment_digest" => round["assignment_digest"]) }
			end

			@case.receipts_for_batch(@batch_id).map do |receipt|
				contradictions = rounds.flat_map do |round|
					check = round["receipt_checks"].find { |item| item["receipt_id"] == receipt["id"] }
					next [] unless check

					value_items = check["value_mismatches"].map do |mismatch|
						{
							"kind" => "value",
							"assignment" => round["assignment"],
							"assignment_digest" => round["assignment_digest"],
							"round_index" => round["round_index"]
						}.merge(mismatch)
					end
					identity_items = check["identity_mismatches"].map do |mismatch|
						{
							"kind" => "identity",
							"assignment" => round["assignment"],
							"assignment_digest" => round["assignment_digest"],
							"round_index" => round["round_index"]
						}.merge(mismatch)
					end
					value_items + identity_items
				end

				dead_end = locate_dead_end(receipt, all_unresolved)
				{
					"conflict_id" => "C-#{receipt["id"]}",
					"receipt" => receipt["id"],
					"title" => receipt["title"],
					"batch_id" => @batch_id,
					"shift" => receipt["shift"],
					"action_seq" => receipt["action_seq"],
					"table" => receipt["table"],
					"observed" => receipt["observed"],
					"identity_at" => receipt["identity_at"] || {},
					"contradictions" => contradictions,
					"unresolved" => all_unresolved,
					"dead_end" => dead_end
				}
			end
		end

		def locate_dead_end(receipt, all_unresolved)
			if all_unresolved.any?
				earliest = all_unresolved.min_by { |event| event["seq"] }
				{
					"seq" => earliest["seq"],
					"action_id" => earliest["action_id"],
					"stage" => earliest["stage"],
					"shift" => earliest["shift"],
					"reason" => earliest["reason"],
					"message" => earliest["message"],
					"lineage" => lineage_until(earliest["seq"])
				}
			else
				{
					"seq" => receipt["action_seq"],
					"action_id" => @case.actions.find { |action| action["seq"] == receipt["action_seq"] }&.dig("action_id"),
					"stage" => "read",
					"shift" => receipt["shift"],
					"reason" => "all_candidates_contradict_observed_reads",
					"message" => "所有允许候选在同一轮真实重放后都与回执已读值抵触，且没有候选在执行期缺失历史。",
					"lineage" => lineage_until(receipt["action_seq"])
				}
			end
		end

		def lineage_until(seq)
			@case.actions_for_batch(@batch_id)
				.sort_by { |action| action["seq"] }
				.select { |action| action["seq"] <= seq }
		end

		def build_trap_analysis(rounds, verified)
			fills = @case.manifest["naive_fills"].to_a.select do |fill|
				@case.receipts_for_batch(@batch_id).any? { |receipt| receipt["id"] == fill["receipt"] }
			end
			fills.map do |fill|
				path = fill["path"]
				slot_id = slot_for_candidate(fill["source_candidate"])
				reproductions = rounds.filter_map do |round|
					check = round["receipt_checks"].find { |item| item["receipt_id"] == fill["receipt"] }
					entry = check&.dig("captured")&.find { |item| item["path"] == path }
					next unless entry && Tree.deep_equal?(entry["value"], fill["draft_value"])

					{
						"round_index" => round["round_index"],
						"assignment" => round["assignment"],
						"assignment_digest" => round["assignment_digest"],
						"verified" => round["ok"]
					}
				end
				{
					"receipt" => fill["receipt"],
					"path" => path,
					"draft_value" => fill["draft_value"],
					"cited_candidate" => fill["source_candidate"],
					"candidate_slot" => slot_id,
					"note" => fill["note"],
					"reproduced_by_rounds" => reproductions,
					"verified_reproduction" => reproductions.any? { |item| item["verified"] },
					"verified_assignments" => verified.map { |round| round["assignment"] }
				}
			end
		end

		def complete_tree(receipt, check)
			completed = deep_copy(receipt["observed"])
			check["fills"].each do |fill|
				Tree.set_path!(completed, fill["path"], fill["value"])
			end
			completed
		end

		def candidate_for(slot_id, candidate_key)
			gap_item = @case.gap(slot_id)
			candidate = gap_item["candidates"].find { |item| item["key"] == candidate_key }
			raise ShiftCheck::Error, "candidate #{candidate_key} missing for slot #{slot_id}" unless candidate

			candidate
		end

		def slot_for_candidate(candidate_key)
			slot = @case.gaps.find { |gap_item| gap_item["candidates"].any? { |candidate| candidate["key"] == candidate_key } }
			slot&.dig("slot")
		end

		def round_evidence(round)
			{
				"run_id" => round["run_id"],
				"round_index" => round["round_index"],
				"assignment_digest" => round["assignment_digest"],
				"actions_touched" => round["stats"],
				"same_round_actual_reads" => true
			}
		end

		def aggregate_stats(rounds)
			{
				"rounds" => rounds.size,
				"actions_executed" => rounds.sum { |round| round["stats"]["actions_executed"] },
				"fibers_created" => rounds.sum { |round| round["stats"]["fibers_created"] }
			}
		end

		def deep_copy(value)
			case value
			when Hash then value.transform_values { |item| deep_copy(item) }
			when Array then value.map { |item| deep_copy(item) }
			else value
			end
		end
	end
end
