# frozen_string_literal: true

require "dry/schema/receiving_desk"

RSpec.describe Dry::Schema::ReceivingDesk::HAMT do
  describe ".set and .get" do
    it "stores and reads back many keys" do
      root = described_class.empty
      500.times { |index| root = described_class.set(root, "key#{index}", index) }

      500.times do |index|
        expect(described_class.get(root, "key#{index}")).to be(index)
      end
      expect(described_class.get(root, "missing")).to be_nil
    end

    it "overwrites a value without touching other keys" do
      root = (1..100).to_a.reduce(described_class.empty) do |node, index|
        described_class.set(node, "key#{index}", index)
      end
      updated = described_class.set(root, "key42", 4242)

      expect(described_class.get(updated, "key42")).to be(4242)
      expect(described_class.get(root, "key42")).to be(42)
      expect(described_class.get(updated, "key41")).to be(41)
    end
  end

  describe ".delete" do
    it "removes keys while keeping old roots readable" do
      root = described_class.empty
      300.times { |index| root = described_class.set(root, index, index) }

      next_root = root
      150.times { |index| next_root = described_class.delete(next_root, index) }

      150.times { |index| expect(described_class.get(next_root, index)).to be_nil }
      (150...300).each { |index| expect(described_class.get(next_root, index)).to be(index) }
      300.times { |index| expect(described_class.get(root, index)).to be(index) }
    end
  end

  describe "hash collisions" do
    it "keeps colliding keys distinct" do
      colliding = Class.new do
        def initialize(name)
          @name = name
        end

        def hash
          999
        end

        def ==(other)
          other.is_a?(self.class) && other.name == @name
        end

        attr_reader :name
      end

      root = described_class.empty
      root = described_class.set(root, colliding.new("a"), 1)
      root = described_class.set(root, colliding.new("b"), 2)
      root = described_class.set(root, colliding.new("c"), 3)

      expect(described_class.get(root, colliding.new("a"))).to be(1)
      expect(described_class.get(root, colliding.new("b"))).to be(2)
      expect(described_class.get(root, colliding.new("c"))).to be(3)

      root = described_class.delete(root, colliding.new("b"))
      expect(described_class.get(root, colliding.new("b"))).to be_nil
      expect(described_class.get(root, colliding.new("a"))).to be(1)
      expect(described_class.get(root, colliding.new("c"))).to be(3)
    end
  end
end
