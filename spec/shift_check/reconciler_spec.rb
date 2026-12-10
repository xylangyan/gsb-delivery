# frozen_string_literal: true

require_relative "../spec_helper"

RSpec.describe ShiftCheck::Runner do
	let(:case_bundle) { ShiftCheck::Case.load(FIXTURE_CASE) }

	describe "original layer" do
		it "confirms only the uniquely verified credentials and fills formal rows" do
			with_tmp_out do |out|
				report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run

				expect(report["summary"]["live_replay_rounds"]).to eq(7)
				expect(report["summary"]["actions_executed"]).to eq(46)
				expect(report["summary"]["fibers_created"]).to eq(17)

				formal = report["formal_rows"].to_h { |row| [row["receipt"], row] }
				expect(formal.keys).to eq(["R1"])
				expect(formal["R1"]["completed_values"]).to eq({
					"unit" => "吨",
					"depot" => "甲仓",
					"seal" => "SEAL-OK",
					"ledger" => {"code" => "L-BETA", "weight" => 1}
				})
				expect(formal["R1"]["filled_paths"]).to eq([["unit"], ["ledger", "code"]])
				expect(formal["R1"]["choices"].map { |choice| choice["slot"] }).to eq(["M1"])

				decisions = report["credential_decisions"].to_h { |decision| [decision["slot"], decision["choice_key"]] }
				expect(decisions).to eq({
					"M1" => "I-M1-INHERIT",
					"M9" => "I-M9-CONFIG-ORPHAN"
				})
			end
		end

		it "keeps two complete compatible witnesses for the unresolved M2 choice" do
			with_tmp_out do |out|
				report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run

				expect(report["witnesses"].size).to eq(2)
				assignments = report["witnesses"].map { |witness| witness["complete_assignment"] }
				expect(assignments).to contain_exactly(
					{"M1" => "I-M1-INHERIT", "M2" => "I-M2-INHERIT-M1"},
					{"M1" => "I-M1-INHERIT", "M2" => "I-M2-CONFIG-BETA"}
				)

				witness_by_m2 = report["witnesses"].to_h do |witness|
					[witness["complete_assignment"]["M2"], witness]
				end
				inherit_witness = witness_by_m2["I-M2-INHERIT-M1"]
				config_witness = witness_by_m2["I-M2-CONFIG-BETA"]

				expect(inherit_witness["completed_receipts"]["R3"]).to eq({
					"seal" => "SEAL-OK", "unit" => "吨", "ledger" => {"code" => "L-BETA"}
				})
				expect(config_witness["completed_receipts"]["R3"]).to eq({
					"seal" => "SEAL-OK", "unit" => "千克", "ledger" => {"code" => "L-BETA"}
				})
				expect(inherit_witness["completed_receipts"]["R1"]).to eq(
					config_witness["completed_receipts"]["R1"]
				)
				expect(inherit_witness["evidence"]["same_round_actual_reads"]).to be(true)
				expect(config_witness["evidence"]["actions_touched"]["action_ids"].size).to eq(9)
			end
		end

		it "points at the resisting receipt and the dead-end history point" do
			with_tmp_out do |out|
				report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run

				expect(report["conflicts"].size).to eq(1)
				conflict = report["conflicts"].first
				expect(conflict["receipt"]).to eq("R4")
				expect(conflict["dead_end"]["seq"]).to eq(12)
				expect(conflict["dead_end"]["action_id"]).to eq("A-0012")
				expect(conflict["dead_end"]["reason"]).to eq("config_original_missing")
				expect(conflict["dead_end"]["lineage"].map { |action| action["seq"] }).to eq([10, 11, 12])

				unit_contradiction = conflict["contradictions"].find do |item|
					item["kind"] == "value" && item["path"] == ["unit"] && item["assignment"]["M3"] == "I-M3-INHERIT-REAL"
				end
				expect(unit_contradiction["observed"]).to eq("千克")
				expect(unit_contradiction["replayed"]).to eq("吨")
			end
		end

		it "writes separated layer artifacts and run history" do
			with_tmp_out do |out|
				report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run
				layer_dir = File.join(out, "layers", "original")

				expect(File.file?(File.join(layer_dir, "report.json"))).to be(true)
				expect(File.file?(File.join(layer_dir, "formal_rows.jsonl"))).to be(true)
				expect(File.file?(File.join(layer_dir, "formal_rows.csv"))).to be(true)
				expect(File.file?(File.join(layer_dir, "witnesses.json"))).to be(true)
				expect(File.file?(File.join(layer_dir, "conflicts.json"))).to be(true)
				expect(File.file?(File.join(layer_dir, "summary.md"))).to be(true)
				expect(File.file?(File.join(out, "runs", "#{report["run_id"]}.json"))).to be(true)
				expect(JSON.parse(File.read(File.join(out, "index.json")))["runs"].size).to eq(1)
			end
		end
	end

	describe "batch cache" do
		it "does not replay independently verified unrelated batches on the second run" do
			with_tmp_out do |out|
				runner = -> { ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run }
				first = runner.call
				expect(first["summary"]["cache_hits"]).to eq([])
				expect(File.file?(File.join(out, "cache", "proofs", "B-ORPHAN-fafd43c79c49.json"))).to be(true)
				expect(Dir.glob(File.join(out, "cache", "proofs", "B-DELTA-*.json"))).to eq([])

				second = runner.call
				expect(second["summary"]["cache_hits"]).to contain_exactly("B-MAIN", "B-ORPHAN")
				expect(second["summary"]["cache_misses"]).to eq(["B-DELTA"])
				expect(second["summary"]["live_replay_rounds"]).to eq(2)
				expect(conclusion_signature(second)).to eq(conclusion_signature(first))

				events = ShiftCheck::Store.new(out).list_events
				live_rounds = events.select { |event| event["event"] == "live" && event["batch_id"] == "B-ORPHAN" }
				expect(live_rounds.size).to eq(1)
			end
		end

		it "replays everything with --no-cache" do
			with_tmp_out do |out|
				ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run
				report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out, use_cache: false).run
				expect(report["summary"]["cache_hits"]).to eq([])
				expect(report["summary"]["live_replay_rounds"]).to eq(7)
			end
		end

		it "verify-batch writes an independent proof for one batch" do
			with_tmp_out do |out|
				runner = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out, use_cache: false)
				report = runner.verify_batch("B-ORPHAN")
				expect(report["kind"]).to eq("verify-batch")
				expect(report["batch_results"].first["rounds_total"]).to eq(1)
				expect(File.file?(File.join(out, "cache", "proofs", "B-ORPHAN-fafd43c79c49.json"))).to be(true)
			end
		end
	end

	describe "correction layers and review order" do
		it "applies exactly one credential correction and opens changed conclusions separately" do
			with_tmp_out do |out|
				original = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out).run
				revision = ShiftCheck::Runner.new(case_bundle, layer: "revision:CORR-1", out_dir: out).run

				expect(revision["summary"]["live_replay_rounds"]).to eq(4)
				expect(revision["summary"]["witnesses"]).to eq(0)
				decisions = revision["credential_decisions"].to_h { |decision| [decision["slot"], decision["choice_key"]] }
				expect(decisions["M2"]).to eq("I-M2-CONFIG-BETA")

				r3 = revision["formal_rows"].find { |row| row["receipt"] == "R3" }
				expect(r3["completed_values"]).to eq({
					"seal" => "SEAL-OK", "unit" => "千克", "ledger" => {"code" => "L-BETA"}
				})

				diff = revision["revision_diff"]
				expect(diff["correction_id"]).to eq("CORR-1")
				expect(diff["credential_changes"]).to eq([
					{"slot" => "M2", "from_choice" => nil, "to_choice" => "I-M2-CONFIG-BETA"}
				])
				expect(diff["resolved_witness_receipts"]).to eq(["R3"])
				expect(File.file?(File.join(out, "layers", "revision-CORR-1", "diff_vs_original.json"))).to be(true)

				original_on_disk = JSON.parse(File.read(File.join(out, "layers", "original", "report.json")))
				expect(original_on_disk["witnesses"].size).to eq(2)
				expect(original_on_disk["formal_rows"].map { |row| row["receipt"] }).to eq(["R1"])
				expect(original["run_id"]).not_to eq(revision["run_id"])
			end
		end

		it "produces identical adjudication regardless of layer review order" do
			with_tmp_out do |out_original_first|
				original_a = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out_original_first).run
				revision_a = ShiftCheck::Runner.new(case_bundle, layer: "revision:CORR-1", out_dir: out_original_first).run

				with_tmp_out do |out_revision_first|
					revision_b = ShiftCheck::Runner.new(case_bundle, layer: "revision:CORR-1", out_dir: out_revision_first).run
					original_b = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: out_revision_first).run

					expect(conclusion_signature(revision_b)).to eq(conclusion_signature(revision_a))
					expect(conclusion_signature(original_b)).to eq(conclusion_signature(original_a))
					expect(revision_b["revision_diff"]).to be_nil
				end
			end
		end

		it "keeps the resisting batch conflicting under every layer" do
			with_tmp_out do |out|
				report = ShiftCheck::Runner.new(case_bundle, layer: "revision:CORR-1", out_dir: out).run
				expect(report["conflicts"].map { |conflict| conflict["receipt"] }).to eq(["R4"])
			end
		end
	end
end
