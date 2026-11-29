# frozen_string_literal: true

require "dry/schema/receiving_desk"

RSpec.describe Dry::Schema::ReceivingDesk::Treap do
  let(:rng) { Random.new(123) }

  def insert_all(keys)
    keys.reduce(nil) do |root, key|
      described_class.insert(root, key, "v#{key}", rng)
    end
  end

  describe "order statistics" do
    it "keeps keys sorted and ranks them by position" do
      keys = (0...200).to_a.shuffle(random: Random.new(9))
      root = insert_all(keys)

      expect(described_class.keys(root)).to eql((0...200).to_a)
      expect((0...200).map { |key| described_class.rank(root, key) }).to eql((0...200).to_a)
      expect((0...200).map { |index| described_class.kth(root, index).key }).to eql((0...200).to_a)
    end

    it "pages without scanning the whole tree" do
      root = insert_all((0...500).to_a)

      page = described_class.page(root, 490, 10)
      expect(page.map(&:first)).to eql((490...500).to_a)
      expect(described_class.page(root, 498, 10).size).to be(2)
    end
  end

  describe "persistence" do
    it "shares nodes after deletes" do
      root = insert_all((0...100).to_a)
      snapshot = root

      (0...50).to_a.shuffle(random: Random.new(4)).each do |key|
        root = described_class.delete(root, key)
      end

      expect(described_class.size(root)).to be(50)
      expect(described_class.keys(snapshot)).to eql((0...100).to_a)
      expect(described_class.keys(root)).to eql((50...100).to_a)
    end

    it "supports reinserting a deleted key" do
      root = insert_all((0...10).to_a)
      root = described_class.delete(root, 5)
      root = described_class.insert(root, 5, "new", rng)

      expect(described_class.keys(root)).to eql((0...10).to_a)
      expect(described_class.kth(root, 5).payload).to eql("new")
    end
  end
end
