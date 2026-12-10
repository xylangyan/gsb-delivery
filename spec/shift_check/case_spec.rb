# frozen_string_literal: true

require_relative "../spec_helper"

RSpec.describe ShiftCheck::Case do
	let(:case_bundle) { ShiftCheck::Case.load(FIXTURE_CASE) }

	describe "loading the handover case" do
		it "loads every artifact" do
			expect(case_bundle.id).to eq("GSB1109-PERSONAL-62456")
			expect(case_bundle.configs.size).to eq(4)
			expect(case_bundle.shifts.size).to eq(6)
			expect(case_bundle.gaps.size).to eq(4)
			expect(case_bundle.actions.size).to eq(15)
			expect(case_bundle.receipts.size).to eq(5)
			expect(case_bundle.corrections.size).to eq(1)
			expect(case_bundle.batches.map { |batch| batch["id"] }).to eq(%w[B-MAIN B-DELTA B-ORPHAN])
		end

		it "computes a stable case digest across loads" do
			again = ShiftCheck::Case.load(FIXTURE_CASE)
			expect(case_bundle.case_digest).to eq(again.case_digest)
			expect(case_bundle.case_digest).to match(/\A[0-9a-f]{64}\z/)
		end

		it "validates cross references and correction scope" do
			expect { case_bundle.load! }.not_to raise_error
			correction = case_bundle.correction("CORR-1")
			expect(correction["targets"].size).to eq(1)
			expect(correction["choice"]["candidate_key"]).to eq("I-M2-CONFIG-BETA")
		end

		it "keeps an unrelated batch fingerprint stable across correction layers" do
			original = case_bundle.batch_fingerprint("B-ORPHAN", "original")
			revision = case_bundle.batch_fingerprint("B-ORPHAN", "revision-CORR-1")
			expect(revision).to eq(original)
		end

		it "changes the touched batch fingerprint under the correction layer" do
			original = case_bundle.batch_fingerprint("B-MAIN", "original")
			revision = case_bundle.batch_fingerprint("B-MAIN", "revision-CORR-1")
			expect(revision).not_to eq(original)
		end

		it "rejects a correction that approves more than one credential" do
			with_tmp_out do |dir|
				FileUtils.cp_r(FIXTURE_CASE, File.join(dir, "case"))
				path = File.join(dir, "case", "corrections.json")
				corrections = JSON.parse(File.read(path))
				corrections.first["targets"] << {"slot" => "M1", "creation" => "CRE-8848"}
				File.write(path, JSON.pretty_generate(corrections))

				expect { ShiftCheck::Case.load(File.join(dir, "case")) }
					.to raise_error(ShiftCheck::CaseError, /exactly one creation credential/)
			end
		end

		it "rejects an unknown revision layer" do
			expect { case_bundle.layer_key_for("revision:NOPE") }
				.to raise_error(ShiftCheck::CaseError, /unknown correction/)
		end
	end
end
