# frozen_string_literal: true

RSpec.describe Dry::Transformer::ImplementationRegistry do
  subject(:registry) { described_class.new }

  def register(warehouse:, name:, version:, function:)
    registry.register(
      warehouse: warehouse, name: name, version: version, fn: function
    )
  end

  describe "#register" do
    it "stores implementations by warehouse, name and version" do
      implementation = register(
        warehouse: "east", name: "rate", version: 1, function: ->(value) { value + 1 }
      )

      expect(implementation).to be_a(Dry::Transformer::Implementation)
      expect(implementation.identity).to eq(["east", "rate", 1])
      expect(registry.fetch(warehouse: "east", name: "rate", version: 1)).to eq(implementation)
    end

    it "keeps separate versions of the same name independent" do
      register(warehouse: "west", name: "rate", version: 1, function: ->(value) { 2 * value })
      register(warehouse: "west", name: "rate", version: 2, function: ->(value) { value + 3 })

      expect(registry.versions(warehouse: "west", name: "rate")).to eq([1, 2])
      expect(registry[warehouse: "west", name: "rate", version: 1].call(4)).to eq(8)
      expect(registry[warehouse: "west", name: "rate", version: 2].call(4)).to eq(7)
    end

    it "refuses to register the same identity twice" do
      register(warehouse: "east", name: "rate", version: 1, function: ->(value) { value + 1 })

      expect {
        register(warehouse: "east", name: "rate", version: 1, function: ->(value) { value })
      }.to raise_error(Dry::Transformer::ImplementationAlreadyRegisteredError)
    end
  end

  describe "#fetch" do
    it "raises when the exact version is missing" do
      register(warehouse: "west", name: "rate", version: 2, function: ->(value) { value + 3 })

      expect {
        registry.fetch(warehouse: "west", name: "rate", version: 1)
      }.to raise_error(Dry::Transformer::ImplementationNotFoundError, /west\/rate v1/)
    end

    it "does not fall back to another version" do
      register(warehouse: "west", name: "rate", version: 2, function: ->(value) { value + 3 })

      expect(registry.contain?(warehouse: "west", name: "rate", version: 1)).to be(false)
    end
  end

  describe "#function" do
    it "builds a regular Dry::Transformer function from an identity" do
      register(warehouse: "east", name: "rate", version: 1, function: ->(value) { value + 1 })

      fn = registry.function("east", "rate", 1)

      expect(fn).to be_a(Dry::Transformer::Function)
      expect(fn.call(3)).to eq(4)
    end

    it "threads curried arguments after the input" do
      register(
        warehouse: "ledger", name: "field", version: 1,
        function: ->(record, key, rate, _function_like) { record.merge(key => rate.call(record[:value])) }
      )
      register(warehouse: "west", name: "rate", version: 1, function: ->(value) { 2 * value })

      fn = registry.function("ledger", "field", 1, :west_field, registry.function("west", "rate", 1), [])

      expect(fn.call(value: 3)).to eq(value: 3, west_field: 6)
    end
  end

  describe "#container" do
    it "exposes implementations in a regular registry" do
      register(warehouse: "east", name: "rate", version: 1, function: ->(value) { value + 1 })
      implementation = registry.fetch(warehouse: "east", name: "rate", version: 1)

      expect(registry.container).to be_contain(implementation.registry_key)
      expect(registry.container[implementation.registry_key].call(3)).to eq(4)
    end
  end
end
