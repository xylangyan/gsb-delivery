# frozen_string_literal: true

require "spec_helper"
require "json"
require "open3"
require "tmpdir"

RSpec.describe Dry::Transformer::RenameKeysComparison do
  subject(:comparator) { described_class }

  describe ".compare" do
    context "with the first supplied comparison" do
      let(:old_chain) do
        [{ a: :u, c: :u }, { u: :x, b: :x }]
      end
      let(:new_chain) do
        [{ a: :x, b: :x, c: :x }]
      end
      let(:options) do
        { required: [:c], optional: [:a, :b] }
      end

      it "reports the full-column collision-source difference" do
        result = comparator.compare(old_chain, new_chain, [:a, :b, :c], options)

        expect(result.status).to eq(:incompatible)
        expect(result).to be_incompatible
        expect(result).not_to be_compatible

        witness = result.witness
        expect(witness.mask).to eq((1 << 3) - 1)
        expect(witness.original_row).to eql(a: :a, b: :b, c: :c)
        expect(witness.old_output).to eql(x: :b)
        expect(witness.new_output).to eql(x: :c)

        difference = witness.differences.first
        expect(difference[:position]).to eq(0)
        expect(difference[:kind]).to eq(:source_column)
        expect(difference[:old_key]).to eq(:x)
        expect(difference[:old_source_column]).to eq(:b)
        expect(difference[:new_key]).to eq(:x)
        expect(difference[:new_source_column]).to eq(:c)
      end

      it "reproduces both reported results through the original rename_keys entry" do
        result = comparator.compare(old_chain, new_chain, [:a, :b, :c], options)
        row = result.witness.original_row

        replay_old = old_chain.reduce(row) do |current, mapping|
          Dry::Transformer::HashTransformations.rename_keys(current, mapping)
        end
        replay_new = new_chain.reduce(row) do |current, mapping|
          Dry::Transformer::HashTransformations.rename_keys(current, mapping)
        end

        expect(replay_old).to eql(result.witness.old_output)
        expect(replay_new).to eql(result.witness.new_output)
        expect(result.to_h[:witness][:replay_script]).to include("Dry::Transformer::HashTransformations.rename_keys")
      end

      it "keeps the missing-b shape equivalent because c supplies x on both sides" do
        row = { a: :a, c: :c }

        old_result = old_chain.reduce(row) do |current, mapping|
          Dry::Transformer::HashTransformations.rename_keys(current, mapping)
        end
        new_result = new_chain.reduce(row) do |current, mapping|
          Dry::Transformer::HashTransformations.rename_keys(current, mapping)
        end

        expect(old_result).to eql(x: :c)
        expect(new_result).to eql(x: :c)
      end
    end

    context "with the identity-rename ordering comparison" do
      it "detects that identity renaming moves a after b" do
        result = comparator.compare(
          [{ a: :a }],
          [],
          [:a, :b],
          required: [:a, :b]
        )

        expect(result.status).to eq(:incompatible)
        expect(result.witness.original_row).to eql(a: :a, b: :b)
        expect(result.witness.old_output).to eql(b: :b, a: :a)
        expect(result.witness.new_output).to eql(a: :a, b: :b)
        expect(result.witness.lineage_old).to eq([[:b, 1], [:a, 0]])
        expect(result.witness.lineage_new).to eq([[:a, 0], [:b, 1]])
        expect(result.witness.differences.first[:kind]).to eq(:output_key_or_order)
      end
    end

    context "input patterns" do
      it "returns a separate reason when no legal column shape exists" do
        result = comparator.compare(
          [{ a: :x }],
          [],
          [:a, :b],
          required: [:a, :b],
          mutually_exclusive: [[:a, :b]]
        )

        expect(result.status).to eq(:invalid_pattern)
        expect(result).to be_invalid_pattern
        expect(result).not_to be_compatible
        expect(result.reason).to include("输入模式无解")
        expect(result.reason).to include(":a")
        expect(result.reason).to include(":b")
        expect(result.witness).to be_nil
      end

      it "respects co-occurrence and mutual-exclusion constraints when selecting a witness" do
        old_chain = [{ a: :x, b: :x, c: :x }]
        new_chain = [{ a: :c, b: :c, c: :c }]

        result = comparator.compare(
          old_chain,
          new_chain,
          [:a, :b, :c],
          required: [:a],
          co_occur: [[:b, :c]],
          mutually_exclusive: [[:a, :b]]
        )

        expect(result.status).to eq(:incompatible)
        present = result.witness.original_row.keys

        expect(present).to include(:a)
        expect(present).not_to include(:b)
        expect(present).not_to include(:c)
      end
    end

    context "key types and chain representations" do
      it "treats strings and symbols with the same text as distinct Hash keys" do
        result = comparator.compare(
          [{ a: :a }],
          [],
          [:a, "a"]
        )

        expect(result.status).to eq(:incompatible)
        expect(result.witness.original_row.keys).to eq([:a, "a"])
        expect(result.witness.old_output.keys).to eq(["a", :a])
        expect(result.witness.new_output.keys).to eq([:a, "a"])
      end

      it "accepts a flat ordered list of rename pairs" do
        result = comparator.compare(
          [[:a, :u], [:u, :x]],
          [{ a: :x }],
          [:a]
        )

        expect(result).to be_compatible
      end

      it "accepts a Hash mode object" do
        result = comparator.compare(
          [{ a: :x }],
          [{ a: :x }],
          [:a],
          required: [:a]
        )

        expect(result).to be_compatible
      end
    end

    context "equivalent chained renames" do
      it "proves a two-step staging chain equivalent to one direct mapping" do
        result = comparator.compare(
          [{ a: :u }, { u: :x }],
          [{ a: :x }],
          [:a, :b]
        )

        expect(result.status).to eq(:compatible)
        expect(result).to be_compatible
        expect(result.witness).to be_nil
        expect(result.stats[:enumerated_shapes]).to eq(0)
      end
    end

    context "large rule sheets" do
      let(:column_count) { 80 }
      let(:columns) { column_count.times.map { |index| :"c#{index}" } }

      it "compares eighty optional columns and one hundred sixty ordered rules quickly" do
        staged_old = [
          columns.map { |column| [column, :"stage_#{column}"] }.to_h,
          columns.map { |column| [:"stage_#{column}", :"out_#{column}"] }.to_h
        ]
        direct_new = [columns.map { |column| [column, :"out_#{column}"] }.to_h]

        elapsed = measure_time do
          @result = comparator.compare(staged_old, direct_new, columns)
        end

        expect(@result).to be_compatible
        expect(@result.stats[:old_rule_count]).to eq(160)
        expect(@result.stats[:new_rule_count]).to eq(80)
        expect(elapsed).to be < 15
      end

      it "finds a collision hidden by one combination among eighty optional columns" do
        large_columns = (77.times.map { |index| :"g#{index}" }) + [:a, :b, :c]
        generic_map = large_columns[0...77].map do |column|
          [column, :"gout_#{column}"]
        end.to_h
        old_chain = [
          generic_map,
          { a: :u, c: :u },
          { u: :x, b: :x }
        ]
        new_chain = [
          generic_map,
          { a: :x, b: :x, c: :x }
        ]

        result = comparator.compare(old_chain, new_chain, large_columns, required: [:c])

        expect(result).to be_incompatible
        expect(result.witness.original_row.size).to eq(80)
        expect(result.witness.original_row[:c]).to eq(:c)
        expect(result.witness.old_output[:x]).to eq(:b)
        expect(result.witness.new_output[:x]).to eq(:c)
      end
    end
  end

  describe "public entry aliases" do
    it "exposes the comparator class and Transformer-level convenience method" do
      expect(Dry::Transformer::RenameKeysComparator).to eq(comparator::Comparator)

      result = Dry::Transformer.compare_rename_keys([{ a: :x }], [], [:a])
      expect(result).to be_incompatible
    end
  end

  describe "command-line entry" do
    let(:executable) { File.expand_path("../../exe/dry-transformer-rename-compare", __dir__) }

    it "reads a JSON rule sheet and prints a reusable report" do
      input = {
        columns: ["a", "b", "c"],
        key_format: "symbol",
        old_chain: [{ a: "u", c: "u" }, { u: "x", b: "x" }],
        new_chain: [{ a: "x", b: "x", c: "x" }],
        mode: { required: ["c"], optional: ["a", "b"] }
      }

      Dir.mktmpdir do |directory|
        input_path = File.join(directory, "rules.json")
        File.write(input_path, JSON.generate(input))

        output, status = Open3.capture2e("ruby", executable, input_path)

        expect(status.exitstatus).to eq(1)
        expect(output).to include("status=incompatible")
        expect(output).to include("old_output={x: :b}")
        expect(output).to include("new_output={x: :c}")
        expect(output).to include("Dry::Transformer::HashTransformations.rename_keys")
      end
    end

    it "returns success for an equivalent JSON rule sheet" do
      input = {
        columns: ["a"],
        key_format: "symbol",
        old_chain: [{ a: "u" }, { u: "x" }],
        new_chain: [{ a: "x" }]
      }

      Dir.mktmpdir do |directory|
        input_path = File.join(directory, "rules.json")
        File.write(input_path, JSON.generate(input))

        output, status = Open3.capture2e("ruby", executable, input_path)

        expect(status.exitstatus).to eq(0)
        expect(output).to include("status=compatible")
      end
    end
  end

  def measure_time
    start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    yield
    Process.clock_gettime(Process::CLOCK_MONOTONIC) - start
  end
end
