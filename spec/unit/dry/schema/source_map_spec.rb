# frozen_string_literal: true

RSpec.describe Dry::Schema::SourceMap do
  subject(:map) { described_class.new }

  describe "recording operations" do
    it "lists moved, copied and deleted original field identities" do
      map.move(:scan_qty, :quantity)
      map.copy(:scan_qty, :quantity_check)
      map.delete(:internal_note)
      map.generate(:total, from: %i[price count], reason: "sum")

      expect(map.operations.map(&:to_h)).to eql(
        [
          {kind: :move, target: %i[quantity], sources: [%i[scan_qty]]},
          {kind: :copy, target: %i[quantity_check], sources: [%i[scan_qty]]},
          {kind: :delete, target: %i[internal_note], sources: []},
          {kind: :generate, target: %i[total], sources: [%i[price], %i[count]], reason: "sum"}
        ]
      )
    end

    it "supports nested paths" do
      map.move([:scan, 0, :qty], [:lines, 0, :quantity])

      expect(map.operations.first.target).to eql([:lines, 0, :quantity])
      expect(map.operations.first.sources).to eql([[:scan, 0, :qty]])
    end

    it "returns self for chaining" do
      expect(map.move(:a, :b)).to be(map)
    end

    it "is empty by default" do
      expect(map).to be_empty
      expect(map.move(:a, :b)).not_to be_empty
    end

    it "rejects recording on a frozen map" do
      map.freeze

      expect { map.move(:a, :b) }.to raise_error(FrozenError)
    end
  end

  describe "#with_source" do
    it "returns a bound copy leaving the original log untouched" do
      bound = map.with_source(scan_qty: "5")

      expect(bound).not_to be(map)
      expect(bound.source_input).to eql(scan_qty: "5")
      expect(map.source_input).to be_nil
    end
  end

  describe "#resolve" do
    let(:input) { {quantity: "abc", quantity_check: "abc", total: 12, name: "Jane"} }

    it "confirms a moved field against the actual input" do
      map.move(:scan_qty, :quantity)

      ref = map.resolve(input).for(:quantity)

      expect(ref.status).to be(:moved)
      expect(ref.input).to eql("abc")
      expect(ref.sources.map(&:to_h)).to eql([{path: %i[scan_qty]}])
      expect(ref).to be_known
    end

    it "maps two identical rows back to the same original field" do
      map.copy(:scan_qty, :quantity)
      map.copy(:scan_qty, :quantity_check)

      resolved = map.resolve(input)

      expect(resolved.for(:quantity).status).to be(:copied)
      expect(resolved.for(:quantity_check).status).to be(:copied)
      expect(resolved.for(:quantity).sources.map(&:path))
        .to eql(resolved.for(:quantity_check).sources.map(&:path))
    end

    it "marks a recorded operation as pending when its target is not in the actual input" do
      map.move(:scan_qty, :missing_target)

      ref = map.resolve(input).for(:missing_target)

      expect(ref.status).to be(:pending)
      expect(ref).to be_pending
      expect(ref.sources).to be_empty
    end

    it "reports generated values separately" do
      map.generate(:total, reason: "sum")

      ref = map.resolve(input).for(:total)

      expect(ref.status).to be(:generated)
      expect(ref).to be_generated
      expect(ref.reason).to eql("sum")
      expect(ref.sources).to be_empty
    end

    it "marks generated values as pending when they are not in the actual input" do
      map.generate(:missing_total)

      expect(map.resolve(input).for(:missing_total).status).to be(:pending)
    end

    it "reports untouched fields as direct sources of themselves" do
      ref = map.resolve(input).for(:name)

      expect(ref.status).to be(:direct)
      expect(ref.input).to eql("Jane")
      expect(ref.sources.map(&:to_h)).to eql([{path: %i[name], value: "Jane"}])
    end

    it "reports unknown paths as pending verification" do
      ref = map.resolve(input).for(:unknown)

      expect(ref.status).to be(:pending)
      expect(ref.to_h).to eql(status: :pending, path: %i[unknown], sources: [])
    end

    it "lists deleted original fields" do
      map.delete(:internal_note)

      resolved = map.resolve(input)

      expect(resolved.deleted).to eql([%i[internal_note]])
      expect(resolved.for(:internal_note).status).to be(:deleted)
    end

    it "resolves nested output paths against nested input" do
      map.move([:scan, 0, :qty], [:lines, 0, :quantity])

      resolved = map.resolve({lines: [{quantity: "abc"}]})

      expect(resolved.for([:lines, 0, :quantity]).input).to eql("abc")
    end

    it "freezes the resolution" do
      expect(map.resolve(input)).to be_frozen
    end

    context "without a bound source input" do
      it "trusts the recorded sources without values" do
        map.generate(:total, from: %i[price count])

        ref = map.resolve(input).for(:total)

        expect(ref.sources.map(&:path)).to eql([%i[price], %i[count]])
        expect(ref.sources.map(&:value?)).to eql([false, false])
      end
    end

    context "with a bound source input" do
      it "captures the values of the original fields that were actually used" do
        map.generate(:total, from: %i[price count], reason: "sum")

        ref = map
          .with_source(price: 3, count: 4)
          .resolve(input)
          .for(:total)

        expect(ref.sources.map(&:to_h)).to eql(
          [{path: %i[price], value: 3}, {path: %i[count], value: 4}]
        )
      end

      it "does not list sources that were not part of the received input" do
        map.generate(:total, from: %i[price count])

        ref = map
          .with_source(price: 3)
          .resolve(input)
          .for(:total)

        expect(ref.sources.map(&:path)).to eql([%i[price]])
      end

      it "can be overridden per resolution" do
        map.move(:scan_qty, :quantity)

        ref = map.resolve(input, source: {scan_qty: "5"}).for(:quantity)

        expect(ref.sources.map(&:to_h)).to eql([{path: %i[scan_qty], value: "5"}])
      end
    end
  end
end
