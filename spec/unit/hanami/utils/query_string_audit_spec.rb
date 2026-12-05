# frozen_string_literal: true

require "hanami/utils/query_string"
require "hanami/utils/query_string/audit"

RSpec.describe Hanami::Utils::QueryString::Audit do
  describe ".parse" do
    let(:headline) { %(p="part=1,extra=2",p=["part=1", nil],deopt=nil) }

    it "keeps original order, ranges and nested nil elements" do
      entries = described_class.parse(headline)

      expect(entries.map(&:index)).to eq([0, 1, 2])
      expect(entries.map(&:name)).to eq(%w[p p deopt])
      expect(entries[0].value).to eq("part=1,extra=2")
      expect(entries[1].value).to eq(["part=1", nil])
      expect(entries[2].value).to be_nil
      expect(entries.flat_map(&:possible_types)).to eq(%i[symbol string] * 3)
    end

    it "reads the whole inspect subset without evaluating Ruby" do
      line = Hanami::Utils::QueryString.call(
        s: "a,b\"c\\d\n",
        i: -42,
        flt: 3.14,
        t: true,
        flg: false,
        n: nil,
        a: [1, ["two", nil], false, []]
      )
      entries = described_class.parse(line).to_h { |entry| [entry.name, entry.value] }

      expect(entries["s"]).to eq("a,b\"c\\d\n")
      expect(entries["i"]).to eq(-42)
      expect(entries["flt"]).to eq(3.14)
      expect(entries["t"]).to be(true)
      expect(entries["flg"]).to be(false)
      expect(entries["n"]).to be_nil
      expect(entries["a"]).to eq([1, ["two", nil], false, []])
    end

    it "parses an empty credential" do
      expect(described_class.parse("")).to eq([])
    end

    it "rejects malformed lines and never evaluates expressions" do
      expect { described_class.parse("x=") }.to raise_error(described_class::FormatError)
      expect { described_class.parse("=1") }.to raise_error(described_class::FormatError)
      expect { described_class.parse("x=(1+2)") }.to raise_error(described_class::FormatError)
      expect { described_class.parse('x=#@host') }.to raise_error(described_class::FormatError)
      expect { described_class.parse('x="unterminated') }.to raise_error(described_class::FormatError)
      expect { described_class.parse("x=[1,") }.to raise_error(described_class::FormatError)
    end
  end

  describe ".interpretations" do
    let(:headline_entries) { described_class.parse(%(p="part=1,extra=2",p=["part=1", nil],deopt=nil)) }

    it "allows identical keys only once per type and literal" do
      interpretations = described_class.interpretations(headline_entries)
      type_pairs = interpretations.map { |interp| interp.type_by_index.values_at(0, 1) }.uniq

      expect(type_pairs).to contain_exactly(%i[symbol string], %i[string symbol])
      expect(interpretations).to all(be_valid_hash)
    end

    it "rebuilds hashes that render back to the exact original line" do
      described_class.interpretations(headline_entries).each do |interpretation|
        expect(Hanami::Utils::QueryString.call(interpretation.to_h)).to eq(
          %(p="part=1,extra=2",p=["part=1", nil],deopt=nil)
        )
      end
    end

    it "keeps every type combination for distinct names" do
      entries = described_class.parse("a=1,b=2")

      expect(described_class.interpretations(entries).size).to eq(4)
    end

    it "cannot build any hash when three occurrences share one name (only two key types exist)" do
      entries = described_class.parse("p=1,p=2,p=3")

      expect(described_class.interpretations(entries)).to be_empty
    end
  end

  describe "amendments" do
    let(:line) { %(p="part=1,extra=2",p=["part=1", nil],deopt=nil) }

    it "narrows occurrences and leaves only compatible receipts" do
      solution = described_class.reconcile(line, [], {}, amendments: { 0 => :symbol })
      typed = solution.solutions.map { |interp| interp.type_by_index.values_at(0, 1) }.uniq

      expect(typed).to eq([%i[symbol string]])
    end

    it "leaves no valid hash when amendments force two identical typed keys" do
      solution = described_class.reconcile(
        line, [], {},
        amendments: { 0 => :symbol, 1 => :symbol }
      )

      expect(solution.solutions).to be_empty
      expect(solution).not_to be_satisfiable
    end

    it "rejects an amendment contradicting an earlier narrowing of the same occurrence" do
      entry = described_class.parse(line).first.narrow(:symbol)

      expect { entry.narrow(:string) }.to raise_error(ArgumentError, /excludes all remaining types/)
    end

    it "references only existing occurrences" do
      expect { described_class.reconcile(line, [], {}, amendments: { 9 => :symbol }) }
        .to raise_error(described_class::ReferenceError, /unknown occurrence/)
    end
  end

  describe ".reconcile" do
    let(:line) { %(p="part=1,extra=2",p=["part=1", nil],deopt=nil) }
    let(:mappings) do
      { jia: { summary: :symbol }, yi: { detail: :string } }
    end

    it "jointly satisfies the array summary receipt and the comma-string detail receipt" do
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrence: 1, single_value: false }] },
        { receiver: :yi, version: "v1",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true }] }
      ]

      solution = described_class.reconcile(line, receipts, mappings)

      expect(solution).to be_satisfiable
      p_types = solution.solutions.map { |interp| interp.type_by_index.values_at(0, 1) }.uniq
      expect(p_types).to eq([%i[string symbol]])
      chosen = solution.report.first["provenance"].to_h { |r| [r["receiver"], r["sources"]] }
      expect(chosen[:jia].first["chosen_occurrence"]).to eq(1)
      expect(chosen[:jia].first["key_type"]).to eq(:symbol)
      expect(chosen[:yi].first["chosen_occurrence"]).to eq(0)
      expect(chosen[:yi].first["key_type"]).to eq(:string)
    end

    it "reports a concrete conflict when both receipts draw on the array occurrence" do
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrence: 1, single_value: false }] },
        { receiver: :yi, version: "v1",
          claims: [{ business_key: :detail, occurrence: 1, single_value: false }] }
      ]

      solution = described_class.reconcile(line, receipts, mappings)

      expect(solution).not_to be_satisfiable
      expect(solution.report.map { |item| item["status"] }).to all(eq("conflict"))
      reasons = solution.report.flat_map { |item| item["conflicts"] }.join
      expect(reasons).to include("mapping requires symbol")
      expect(reasons).to include("mapping requires string")
    end

    it "lets a receipt offer several candidate occurrences and records the source actually used" do
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrences: [0, 1], single_value: false,
                     value: ["part=1", nil] }] }
      ]

      solution = described_class.reconcile(line, receipts, mappings)

      expect(solution).to be_satisfiable
      source = solution.report.first["provenance"].first["sources"].first
      expect(source["candidate_occurrences"]).to eq([0, 1])
      expect(source["chosen_occurrence"]).to eq(1)
    end

    it "fails a single-value alias sourced from an array without dropping the nil item" do
      entries = described_class.parse(line)
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrence: 1, single_value: true }] }
      ]
      rule = described_class.reconcile(line, receipts, mappings).rules.first
      interpretation = described_class::Interpretation.new(
        entries, { 0 => :string, 1 => :symbol, 2 => :symbol }
      )

      expect(rule.satisfied_by?(interpretation)).to be(false)
      expect(rule.conflicts(interpretation).join).to include("nil elements are still provided items")
      expect(entries[1].value).to eq(["part=1", nil])
    end

    it "verifies claimed values and flags mismatches" do
      receipts = [
        { receiver: :yi, version: "v1",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true,
                     value: "part=1,extra=2" }] }
      ]
      expect(described_class.reconcile(line, receipts, mappings)).to be_satisfiable

      bad_receipts = [
        { receiver: :yi, version: "v1",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true,
                     value: "different" }] }
      ]
      expect(described_class.reconcile(line, bad_receipts, mappings)).not_to be_satisfiable
    end

    it "keeps only receipts compatible with a later amendment" do
      receipts = [
        { receiver: :yi, version: "v2",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true }] }
      ]

      expect(described_class.reconcile(line, receipts, mappings)).to be_satisfiable
      amended = described_class.reconcile(line, receipts, mappings, amendments: { 0 => :symbol })

      expect(amended).not_to be_satisfiable
      expect(amended.report.flat_map { |item| item["conflicts"] }.join)
        .to include("mapping requires string")
    end

    it "rejects same-version receivers demanding different types for one occurrence" do
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrence: 0, single_value: true }] },
        { receiver: :yi, version: "v1",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true }] }
      ]

      solution = described_class.reconcile(line, receipts, mappings)

      expect(solution).not_to be_satisfiable
      expect(solution.report.flat_map { |item| item["conflicts"] }.join)
        .to include("has no compatible source")
    end

    it "accepts receipts from different versions that agree on one hash" do
      receipts = [
        { receiver: :jia, version: "v1",
          claims: [{ business_key: :summary, occurrence: 1, single_value: false }] },
        { receiver: :yi, version: "v2",
          claims: [{ business_key: :detail, occurrence: 0, single_value: true }] }
      ]

      expect(described_class.reconcile(line, receipts, mappings)).to be_satisfiable
    end

    it "rejects unknown receivers, mappings and occurrences" do
      expect do
        described_class.reconcile(line, [{ receiver: :unknown, version: "v1", claims: [] }], {})
      end.to raise_error(described_class::ReferenceError, /no type mapping/)

      receipts = [{ receiver: :jia, version: "v1",
                    claims: [{ business_key: :missing, occurrence: 0, single_value: true }] }]
      expect { described_class.reconcile(line, receipts, mappings) }
        .to raise_error(described_class::ReferenceError, /no mapping/)

      receipts = [{ receiver: :jia, version: "v1",
                    claims: [{ business_key: :summary, occurrence: 9, single_value: true }] }]
      expect { described_class.reconcile(line, receipts, mappings) }
        .to raise_error(described_class::ReferenceError, /unknown occurrence/)

      receipts = [{ receiver: :jia, version: "v1",
                    claims: [{ business_key: :summary, occurrences: [1, 9], single_value: false }] }]
      expect { described_class.reconcile(line, receipts, mappings) }
        .to raise_error(described_class::ReferenceError, /unknown occurrence/)
    end
  end

  describe "round trip" do
    it "always includes the original mixed-key hash among the interpretations" do
      rng = Random.new(42)
      literals = [1, -7, 3.14, true, false, nil, "part=1", "a,b", "quote\"x"]
      50.times do
        hash = {}
        4.times do |idx|
          name = "k#{idx % 3}"
          key = rng.rand(2).zero? ? name.to_sym : name
          value =
            if rng.rand(3).zero?
              Array.new(rng.rand(0..3)) { rng.rand(2).zero? ? literals.sample(random: rng) : nil }
            else
              literals.sample(random: rng)
            end
          hash[key] = value unless hash.key?(key)
        end
        line = Hanami::Utils::QueryString.call(hash)
        entries = described_class.parse(line)
        rebuilt = described_class.interpretations(entries).map(&:to_h)

        expect(rebuilt).to include(hash)
        expect(described_class.interpretations(entries)).to all(be_valid_hash)
      end
    end
  end
end
