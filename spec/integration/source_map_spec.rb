# frozen_string_literal: true

RSpec.describe "Source maps" do
  subject(:schema) do
    Dry::Schema.Params do
      required(:quantity).filled(:integer)
      required(:total).filled(:integer)
      optional(:name).maybe(:string)
    end
  end

  let(:source_map) do
    Dry::Schema::SourceMap.new
      .move(:scan_qty, :quantity)
      .generate(:total, from: %i[price count], reason: "sum")
      .delete(:internal_note)
  end

  let(:input) { {quantity: "abc", total: 12, name: "Jane"} }

  context "without a source map" do
    it "returns the original-style reply" do
      result = schema.(input)

      expect(result).to be_failure
      expect(result.output).to eql(quantity: "abc", total: 12, name: "Jane")
      expect(result.errors.to_h).to eql(quantity: ["must be an integer"])
      expect(result.source_map).to be_nil
      expect(result.source_for(:quantity)).to be_nil
      expect(result.error_sources).to eql({})
    end

    it "accepts a bare keyword-style hash" do
      result = schema.(quantity: "1", total: 2)

      expect(result).to be_success
    end
  end

  context "with a source map" do
    it "does not change the returned values, status or error messages" do
      with_map = schema.(input, source_map)
      without_map = schema.(input)

      expect(with_map.output).to eql(without_map.output)
      expect(with_map.success?).to be(without_map.success?)
      expect(with_map.errors.to_h).to eql(without_map.errors.to_h)
    end

    it "accepts the map keyword-style" do
      result = schema.(input, source_map: source_map)

      expect(result.source_for(:quantity).status).to be(:moved)
    end

    it "locates the original field of a moved value" do
      result = schema.(input, source_map.with_source(scan_qty: "abc"))

      ref = result.source_for(:quantity)

      expect(ref.status).to be(:moved)
      expect(ref.sources.map(&:to_h)).to eql([{path: %i[scan_qty], value: "abc"}])
    end

    it "locates both original fields of a computed value" do
      result = schema.(
        {quantity: "1", total: "x"},
        source_map.with_source(scan_qty: "1", price: 3, count: 4)
      )

      ref = result.error_sources[[:total]]

      expect(ref.status).to be(:generated)
      expect(ref.reason).to eql("sum")
      expect(ref.sources.map(&:to_h)).to eql(
        [{path: %i[price], value: 3}, {path: %i[count], value: 4}]
      )
    end

    it "does not list a source that was not part of the received input" do
      result = schema.(
        {quantity: "1", total: "x"},
        source_map.with_source(scan_qty: "1", price: 3)
      )

      expect(result.source_for(:total).sources.map(&:path)).to eql([%i[price]])
    end

    it "marks errors without a confirmable source as pending verification" do
      result = schema.({total: 1}, source_map)

      expect(result.error_sources[[:quantity]].status).to be(:pending)
    end

    it "reports untouched fields as direct" do
      result = schema.({quantity: "1", total: 2, name: 1}, source_map)

      ref = result.error_sources[[:name]]

      expect(ref.status).to be(:direct)
      expect(ref.sources.map(&:to_h)).to eql([{path: %i[name], value: 1}])
    end

    it "maps two identical rows back to the same original field" do
      copy_schema = Dry::Schema.Params do
        required(:qty_a).filled(:integer)
        required(:qty_b).filled(:integer)
      end

      map = Dry::Schema::SourceMap.new
        .copy(:scan_qty, :qty_a)
        .copy(:scan_qty, :qty_b)
        .with_source(scan_qty: "5")

      result = copy_schema.({qty_a: "x", qty_b: "x"}, map)

      expect(result.error_sources[[:qty_a]].sources.map(&:to_h))
        .to eql(result.error_sources[[:qty_b]].sources.map(&:to_h))
      expect(result.error_sources[[:qty_a]].sources.map(&:path)).to eql([%i[scan_qty]])
    end

    it "resolves the map once per call against the actual input" do
      map = Class.new do
        attr_reader :resolved

        def initialize
          @resolved = []
        end

        def resolve(input)
          @resolved << input
          Dry::Schema::SourceMap.new.resolve(input)
        end
      end.new

      schema.(input, map)

      expect(map.resolved).to eql([input])
    end
  end

  context "with nested validation in the same service call" do
    it "keeps the provenance of both results separate" do
      inner_schema = Dry::Schema.Params do
        required(:code).filled(:string)
      end
      inner_map = Dry::Schema::SourceMap.new.move(:scan_code, :code)
      inner_result = nil

      outer_schema = Dry::Schema.Params do
        required(:quantity).filled(:integer)

        after(:rule_applier) do |_result|
          inner_result = inner_schema.({code: 123}, inner_map)
        end
      end

      outer_map = Dry::Schema::SourceMap.new.move(:scan_qty, :quantity)
      outer_result = outer_schema.({quantity: "abc"}, outer_map)

      expect(outer_result.source_map).not_to be(inner_result.source_map)
      expect(outer_result.source_for(:quantity).status).to be(:moved)
      expect(outer_result.source_for(:quantity).sources.map(&:path)).to eql([%i[scan_qty]])
      expect(inner_result.source_for(:code).status).to be(:moved)
      expect(inner_result.source_for(:code).sources.map(&:path)).to eql([%i[scan_code]])
    end

    it "keeps completed results intact when a later call is cancelled mid-way" do
      result = schema.(input, source_map)

      cancelling = Dry::Schema.Params do
        required(:quantity).filled(:integer)

        after(:value_coercer) { |_result| raise "cancelled" }
      end

      expect { cancelling.({quantity: "1"}, source_map) }.to raise_error("cancelled")

      expect(result.source_for(:quantity).status).to be(:moved)
      expect(result.source_map).to be_frozen
      expect(schema.(input, source_map).source_for(:quantity).status).to be(:moved)
    end
  end

  context "with retries" do
    it "does not inherit confirmed facts from a previous call" do
      first = schema.({quantity: "1", total: 2}, source_map)
      second = schema.({total: 2}, source_map)

      expect(first.source_for(:quantity).status).to be(:moved)
      expect(first.source_for(:quantity).input).to eql("1")
      expect(second.source_for(:quantity).status).to be(:pending)
    end

    it "does not inherit unconfirmed drafts from a previous call" do
      first = schema.({total: 2}, source_map)
      second = schema.({quantity: "3", total: 2}, source_map)

      expect(first.source_for(:quantity).status).to be(:pending)
      expect(second.source_for(:quantity).status).to be(:moved)
      expect(second.source_for(:quantity).input).to eql("3")
    end
  end
end
