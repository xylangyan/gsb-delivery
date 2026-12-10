# frozen_string_literal: true

require "securerandom"
require "set"

module ShiftCheck
	# Orchestrates a full case run: resolves the layer/correction pins, executes
	# batches independently, reuses integrity-bound batch proofs for unrelated
	# already-verified batches, assembles the separated report and persists it
	# through Store.
	#
	# Replay adjudication never reads previous run outputs: every conclusion is
	# rebuilt from the immutable case bundle plus the selected correction layer,
	# which makes review order irrelevant to new receipts.
	class Runner
		attr_reader :case_bundle, :layer, :layer_key, :store, :use_cache

		def initialize(case_bundle, layer: "original", out_dir: "out", use_cache: true)
			@case_bundle = case_bundle
			@layer = layer
			@layer_key = case_bundle.layer_key_for(layer)
			@store = Store.new(out_dir)
			@use_cache = use_cache
			@active_corrections = active_corrections
			@pins = build_pins
		end

		def run(batch_ids = nil, kind: "reconcile")
			run_id = generate_run_id(kind == "verify-batch" ? "verify" : "run")
			selected = batch_ids || case_bundle.batch_order
			selected = Array(selected)

			batch_results = []
			cache_hits = []
			cache_misses = []
			audit_rounds = []
			live_rounds = 0
			live_actions = 0
			live_fibers = 0
			now = Time.now.utc.iso8601

			selected.each do |batch_id|
				fingerprint = case_bundle.batch_fingerprint(batch_id, @layer_key)
				cached_result = @use_cache ? @store.find_proof(batch_id, fingerprint) : nil

				if cached_result
					cached_result["execution"] = "cache"
					cached_result["cached_from_run_id"] = cached_result["run_id"]
					cached_result["cached_at"] = now
					batch_results << cached_result
					cache_hits << batch_id
					@store.record_event(
						"event" => "cache_hit", "at" => now, "run_id" => run_id,
						"batch_id" => batch_id, "fingerprint" => fingerprint,
						"layer_key" => @layer_key
					)
					next
				end

				result = BatchReconciler.new(
					case_bundle, batch_id,
					pins: pins_for_batch(batch_id),
					run_id: run_id,
					layer_key: @layer_key
				).call
				result["execution"] = "live"
				batch_results << result
				cache_misses << batch_id
				live_rounds += result["rounds_total"]
				live_actions += result["stats_totals"]["actions_executed"]
				live_fibers += result["stats_totals"]["fibers_created"]
				result["rounds"].each { |round| audit_rounds << round.merge("batch_id" => batch_id) }

				@store.record_event(
					"event" => "live", "at" => now, "run_id" => run_id,
					"batch_id" => batch_id, "fingerprint" => fingerprint,
					"layer_key" => @layer_key,
					"rounds" => result["rounds_total"],
					"verified_rounds" => result["rounds_verified"],
					"actions_executed" => result["stats_totals"]["actions_executed"],
					"fibers_created" => result["stats_totals"]["fibers_created"],
					"conflicts" => result["conflicts"].size
				)

				@store.save_proof(result) if result["conflicts"].empty?
			end

			report = build_report(
				run_id, kind, batch_results, cache_hits, cache_misses,
				audit_rounds, live_rounds, live_actions, live_fibers
			)

			if @layer_key.start_with?("revision-")
				original_report = @store.load_layer_report("original")
				if original_report
					report["revision_diff"] = LayerDiff.compute(case_bundle, original_report, report)
				end
			end

			@store.write_run(report)
			if kind == "reconcile"
				@store.publish_layer(report)
				@store.update_index(report)
			else
				@store.append_run_index(report)
			end
			report
		end

		def verify_batch(batch_id)
			unless case_bundle.batch(batch_id)
				raise CaseError, "unknown batch #{batch_id.inspect}"
			end

			run([batch_id], kind: "verify-batch")
		end

		private

		def active_corrections
			return [] if @layer_key == "original"

			correction_id = @layer_key.sub(/\Arevision-/, "")
			[case_bundle.correction(correction_id)].compact
		end

		def build_pins
			pins = {}
			@active_corrections.each do |correction|
				(correction["targets"] || []).each do |target|
					pins[target["slot"]] = correction.dig("choice", "candidate_key")
				end
			end
			pins
		end

		def pins_for_batch(batch_id)
			slot_ids = case_bundle.gaps_for_batch(batch_id).map { |gap_item| gap_item["slot"] }
			@pins.slice(*slot_ids)
		end

		def generate_run_id(prefix)
			"#{prefix}-#{Time.now.utc.strftime("%Y%m%dT%H%M%SZ")}-#{SecureRandom.hex(3)}"
		end

		def build_report(run_id, kind, batch_results, cache_hits, cache_misses,
				audit_rounds, live_rounds, live_actions, live_fibers)
			formal_rows = batch_results.flat_map { |batch| batch["formal_rows"] }
			decisions = batch_results.flat_map { |batch| batch["credential_decisions"] }
			witnesses = batch_results.flat_map { |batch| batch["witnesses"] }
			conflicts = batch_results.flat_map { |batch| batch["conflicts"] }
			traps = batch_results.flat_map { |batch| batch["trap_analysis"] }

			{
				"schema" => "shift-check/report@1",
				"kind" => kind,
				"run_id" => run_id,
				"engine_version" => ShiftCheck::VERSION,
				"ruby_version" => RUBY_VERSION,
				"case_id" => case_bundle.id,
				"case_digest" => case_bundle.case_digest,
				"layer" => @layer,
				"layer_key" => @layer_key,
				"corrections_applied" => @active_corrections.map do |correction|
					{
						"id" => correction["id"],
						"title" => correction["title"],
						"targets" => correction["targets"],
						"choice" => correction["choice"]
					}
				end,
				"generated_at" => Time.now.utc.iso8601,
				"options" => {"use_cache" => @use_cache},
				"summary" => {
					"batches_total" => batch_results.size,
					"live_replay_rounds" => live_rounds,
					"actions_executed" => live_actions,
					"fibers_created" => live_fibers,
					"cache_hits" => cache_hits,
					"cache_misses" => cache_misses,
					"formal_rows" => formal_rows.size,
					"credential_decisions" => decisions.size,
					"witnesses" => witnesses.size,
					"conflict_receipts" => conflicts.map { |conflict| conflict["receipt"] }.uniq
				},
				"formal_rows" => formal_rows,
				"credential_decisions" => decisions,
				"witnesses" => witnesses,
				"conflicts" => conflicts,
				"trap_analysis" => traps,
				"batch_results" => batch_results,
				"replay_audit" => {
					"rounds_executed" => live_rounds,
					"action_executions" => live_actions,
					"fibers_created" => live_fibers,
					"rounds" => audit_rounds
				}
			}
		end
	end

	# Computes the conclusion deltas between the frozen original layer and a
	# correction revision layer. The replay itself never consumes these reports;
	# this diff is only for the separate "open changed conclusions" view.
	module LayerDiff
		module_function

		def compute(case_bundle, original, revision)
			original_decisions = index_by(original["credential_decisions"], "slot")
			revision_decisions = index_by(revision["credential_decisions"], "slot")
			original_rows = index_by(original["formal_rows"], "receipt")
			revision_rows = index_by(revision["formal_rows"], "receipt")

			credential_changes = (original_decisions.keys | revision_decisions.keys).filter_map do |slot|
				from = original_decisions[slot]&.dig("choice_key")
				to = revision_decisions[slot]&.dig("choice_key")
				next if from == to

				{"slot" => slot, "from_choice" => from, "to_choice" => to}
			end

			formal_row_changes = (original_rows.keys | revision_rows.keys).filter_map do |receipt|
				old_row = original_rows[receipt]
				new_row = revision_rows[receipt]
				if old_row && new_row
					if Canonical.dump(old_row["completed_values"]) != Canonical.dump(new_row["completed_values"])
						{
							"receipt" => receipt, "status" => "changed",
							"from" => Canonical.dump(old_row["completed_values"]),
							"to" => Canonical.dump(new_row["completed_values"])
						}
					end
				elsif new_row
					{
						"receipt" => receipt, "status" => "added_formal_row",
						"detail" => "原层该回执仅以见证保留空值解释，更正后获得唯一确认的正式行",
						"to" => Canonical.dump(new_row["completed_values"])
					}
				elsif old_row
					{"receipt" => receipt, "status" => "removed"}
				end
			end

			{
				"schema" => "shift-check/layer-diff@1",
				"correction_id" => revision["corrections_applied"].first&.dig("id"),
				"original_run_id" => original["run_id"],
				"revision_run_id" => revision["run_id"],
				"computed_at" => Time.now.utc.iso8601,
				"credential_changes" => credential_changes,
				"formal_row_changes" => formal_row_changes,
				"resolved_witness_receipts" => resolved_witness_receipts(case_bundle, original, revision_rows)
			}
		end

		def index_by(records, key)
			records.each_with_object({}) { |record, output| output[record[key]] = record }
		end

		def resolved_witness_receipts(case_bundle, original, revision_rows)
			witnessed = Set.new
			original["batch_results"].each do |batch|
				differing_slots = batch["witnesses"].flat_map { |witness| witness["differing_slots"] }.uniq
				next if differing_slots.empty?

				case_bundle.receipts_for_batch(batch["batch_id"]).each do |receipt|
					dependent = receipt["reads"].map { |projection| projection["slot"] }.compact
					witnessed << receipt["id"] if dependent.any? { |slot| differing_slots.include?(slot) }
				end
			end
			witnessed.select { |receipt_id| revision_rows.key?(receipt_id) }.sort
		end
	end
end
