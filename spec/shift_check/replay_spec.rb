# frozen_string_literal: true

require_relative "../spec_helper"

RSpec.describe ShiftCheck::Replay do
	let(:case_bundle) { ShiftCheck::Case.load(FIXTURE_CASE) }

	describe "real Fiber execution of the B-MAIN chain" do
		let(:round) do
			ShiftCheck::Replay.new(
				case_bundle, "B-MAIN",
				{"M1" => "I-M1-INHERIT", "M2" => "I-M2-INHERIT-M1"},
				round_index: 0, run_id: "spec-run"
			).execute
		end

		it "executes every action of the lineage in one round and creates one fiber per shift" do
			expect(round["stats"]["actions_executed"]).to eq(9)
			expect(round["stats"]["fibers_created"]).to eq(3)
			expect(round["stats"]["seq_first"]).to eq(1)
			expect(round["stats"]["seq_last"]).to eq(9)
			expect(round["stats"]["action_ids"]).to eq(
				%w[A-0001 A-0002 A-0003 A-0004 A-0005 A-0006 A-0007 A-0008 A-0009]
			)
		end

		it "captures the mixed top-level / shared-inner values from the same round" do
			r1 = round["reads"]["R1"]["flat"]
			expect(r1[["unit"]]).to eq("吨")
			expect(r1[["depot"]]).to eq("甲仓")
			expect(r1[["ledger", "code"]]).to eq("L-BETA")
			expect(r1[["ledger", "weight"]]).to eq(1)

			identities = round["reads"]["R1"]["identities"]
			expect(identities[["depot"]]).to eq("cfg:REG-ALPHA#sha256:1111aaaa")
			expect(identities[["ledger", "weight"]]).to eq("cfg:REG-BETA#sha256:2222bbbb")
		end

		it "keeps the earlier R0 read at its historical ALPHA inner value" do
			r0 = round["reads"]["R0"]["flat"]
			expect(r0[["unit"]]).to eq("吨")
			expect(r0[["ledger", "code"]]).to eq("L-ALPHA")
		end

		it "records the logged nested sharing action" do
			expect(round["shared_refs"].size).to eq(1)
			share = round["shared_refs"].first
			expect(share["seq"]).to eq(5)
			expect(share["path"]).to eq(["ledger"])
			expect(share["source_config"]).to eq("CFG-BETA")
		end

		it "resolves the M2 inheritance chain through S2's bound slot" do
			r3 = round["reads"]["R3"]["flat"]
			expect(r3[["seal"]]).to eq("SEAL-OK")
			expect(r3[["unit"]]).to eq("吨")
			expect(r3[["ledger", "code"]]).to eq("L-BETA")
		end

		it "reports the missing config candidate as an unresolved dead end" do
			ghost = ShiftCheck::Replay.new(
				case_bundle, "B-DELTA",
				{"M3" => "I-M3-CONFIG-GHOST"}, round_index: 1
			).execute
			expect(ghost["unresolved"].size).to eq(1)
			event = ghost["unresolved"].first
			expect(event["reason"]).to eq("config_original_missing")
			expect(event["seq"]).to eq(12)
		end
	end

	describe "Ruby Fiber storage semantics that the engine relies on" do
		it "shallow-copies top-level keys while sharing nested records by reference" do
			shared_nested = {"code" => "L-SHARED"}
			parent_record = {"unit" => "吨", "ledger" => shared_nested}
			observed = {}

			Fiber.new(storage: {credential: parent_record}) do
				Fiber.new do
					child_record = Fiber[:credential]
					observed[:top_level_copied] = child_record.equal?(Fiber.current.storage[:credential])
					child_record["ledger"]["code"] = "MUTATED"
					observed[:nested_shared] = child_record["ledger"].equal?(shared_nested)
				end.resume
			end.resume

			expect(observed[:nested_shared]).to be(true)
			expect(shared_nested["code"]).to eq("MUTATED")
			expect(parent_record["ledger"]["code"]).to eq("MUTATED")
		end

		it "isolates top-level writes between parent and child fibers" do
			parent_value = Fiber.new(storage: {scalar: "parent"}) do
				Fiber.new do
					Fiber[:scalar] = "child"
				end.resume
				Fiber[:scalar]
			end.resume

			expect(parent_value).to eq("parent")
		end
	end
end
