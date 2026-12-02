# encoding: utf-8
#
# Pre-release HOCON comparison invariants. These tests pin the behavior that
# the reusable release_diff tooling must preserve, and exercise the real
# ruby-hocon parser through clean subprocess replays.

require "yaml"
require "json"

RELEASE_DIR = File.expand_path("../../../release_diff", File.dirname(__FILE__))
require File.join(RELEASE_DIR, "tools", "replay.rb")

module ReplaySpec
  CONTRACT = YAML.safe_load(File.read(File.join(RELEASE_DIR, "env_contract.yml")))

  def self.alpha_variables
    CONTRACT.fetch("repos").fetch("alpha").fetch("groups").first.fetch("variables")
  end

  def self.unset
    Replay.const_get(:UNSET)
  end
end

RSpec.describe "pre-release HOCON replay" do
  let(:variables) { ReplaySpec.alpha_variables }
  let(:space) { Replay::ScenarioSpace.new(variables) }
  let(:configs) { ReplaySpec::CONTRACT.fetch("configs") }
  let(:process) { Replay::NativeProcess.new(configs) }
  let(:all_names) { variables.keys }
  let(:unset) { ReplaySpec.unset }

  def assignment(overrides = {})
    all_names.each_with_object({}) { |name, acc| acc[name] = unset }.merge(overrides)
  end

  def alpha_record(env_assignment)
    record = process.run(env_assignment, all_names, { "alpha" => {} }, {})
    record.fetch("repos").fetch("alpha")
  end

  describe Replay::ScenarioSpace do
    it "excludes every combination that opens a source without its approval" do
      legal = space.legal_assignments
      expect(legal.size).to eq(243)
      expect(space.raw_count - legal.size).to eq(189)

      illegal = legal.any? do |a|
        variables.any? do |name, meta|
          next false unless meta.fetch("kind") == "source"
          value = a.fetch(name)
          next false if value == unset || value == ""

          a.fetch(meta.fetch("gated_by")) != "true"
        end
      end
      expect(illegal).to be(false)
    end

    it "treats unset and the empty string as distinct assignments" do
      legal = space.legal_assignments
      unset_cases = legal.count { |a| a.fetch("APP_ALPHA_PRIMARY_SOURCE") == unset }
      empty_cases = legal.count { |a| a.fetch("APP_ALPHA_PRIMARY_SOURCE") == "" }
      expect(unset_cases).to be > 0
      expect(empty_cases).to be > 0
    end
  end

  describe Replay::StaticCheck do
    it "proves only the optional override ordering changed" do
      result = described_class.new(ReplaySpec::CONTRACT).run
      expect(result.fetch("non_override_text_identical")).to be(true)
      expect(result.fetch("override_lines_same_set")).to be(true)
      expect(result.fetch("override_order_swapped")).to be(true)
      expect(result.fetch("parsed_config_identical_without_selection")).to be(true)
    end
  end

  describe "native replay" do
    it "keeps the base source when neither override layer is open" do
      record = alpha_record(assignment)
      %w[old new].each do |version|
        expect(record.fetch(version).fetch("selection")).to eq("base")
      end
    end

    it "distinguishes a genuinely unset variable from an empty string" do
      unset_record = alpha_record(
        assignment("APP_ALPHA_PRIMARY_APPROVED" => "true")
      )
      empty_record = alpha_record(
        assignment(
          "APP_ALPHA_PRIMARY_APPROVED" => "true",
          "APP_ALPHA_PRIMARY_SOURCE" => ""
        )
      )
      expect(unset_record.fetch("old").fetch("selection")).to eq("base")
      expect(empty_record.fetch("old").fetch("selection")).to eq("")
    end

    it "agrees between old and new when only one approval is open" do
      record = alpha_record(
        assignment(
          "APP_ALPHA_SECONDARY_APPROVED" => "true",
          "APP_ALPHA_SECONDARY_SOURCE" => "secondary"
        )
      )
      # identical single override regardless of line order
      expect(record.fetch("old").fetch("selection")).to eq("secondary")
      expect(record.fetch("new").fetch("selection")).to eq("secondary")
    end

    it "diverges when both approvals are open with different sources" do
      record = alpha_record(
        assignment(
          "APP_ALPHA_PRIMARY_APPROVED" => "true",
          "APP_ALPHA_SECONDARY_APPROVED" => "true",
          "APP_ALPHA_PRIMARY_SOURCE" => "primary",
          "APP_ALPHA_SECONDARY_SOURCE" => "secondary"
        )
      )
      expect(record.fetch("old").fetch("selection")).to eq("secondary")
      expect(record.fetch("new").fetch("selection")).to eq("primary")
    end

    it "does not equate a bare empty list with a native parse failure" do
      paths = {
        "alpha" => [
          "repos/alpha/sources/primary.json",
          "repos/alpha/sources/secondary.json"
        ]
      }
      record = process.run(assignment, [], {}, paths)
      primary, secondary = record.fetch("probes").fetch("alpha")
      expect(primary.fetch("outcome")).to include("ok")
      expect(primary.fetch("outcome").fetch("ok").fetch("items")).to eq([])
      expect(secondary.fetch("outcome")).to include("error")
      expect(secondary.dig("outcome", "error", "class"))
        .to eq("Hocon::ConfigError::ConfigWrongTypeError")
    end

    it "records unknown extensions and malformed JSON as native errors, not values" do
      paths = {
        "alpha" => [
          "repos/alpha/manifests/broken.json",
          "repos/alpha/manifests/notes.txt"
        ]
      }
      record = process.run(assignment, [], {}, paths)
      record.fetch("probes").fetch("alpha").each do |probe|
        expect(probe.fetch("outcome")).to include("error")
      end
    end

    it "falls back to the previous paths assignment when the optional layer is unset" do
      record = alpha_record(assignment)
      %w[old new].each do |version|
        expect(record.fetch(version).fetch("paths")).to eq(["/var/log/alpha/core"])
      end
    end

    it "appends a path through the same key using += when the layer is set" do
      record = alpha_record(
        assignment("APP_ALPHA_EXTRA_PATH" => "/var/log/alpha/ticket-extra")
      )
      %w[old new].each do |version|
        expect(record.fetch(version).fetch("paths"))
          .to eq(["/var/log/alpha/core", "/var/log/alpha/ticket-extra"])
      end
    end
  end
end
