require "tempfile"

describe "Stupidedi::Recovery" do
  using Stupidedi::Refinements

  let(:separators) { Stupidedi::Reader::Separators.default }

  let(:definition) do
    Stupidedi::Recovery::Definition.new(fees: { PA: 2, PB: 1 })
  end

  let(:equal_fee_definition) do
    Stupidedi::Recovery::Definition.new(fees: { PA: 2, PB: 2 })
  end

  let(:prefix) { "ST*1~CC*7~" }
  let(:worn_segment) { "ZZ*?~" }
  let(:worn_offset) { (prefix + worn_segment).index(worn_segment) }
  let(:sealed_prefix) { prefix + worn_segment }

  def ingestor(defn = definition, worn = [worn_offset])
    Stupidedi::Recovery::Ingestor.new(defn, worn: worn, separators: separators)
  end

  describe "viable prefix states before the tail" do
    it "keeps both loop attributions open instead of confirming the first CC" do
      ing = ingestor
      sealed = ing.receive_prefix(sealed_prefix, :envelope)

      expect(sealed).to eq(2)
      states = ing.viable_prefixes.map { |h| [h.anchors, h.used_codes, h.fee] }

      expect(states).to include([[:LA], { LA: :PA }, 2])
      expect(states).to include([[:LB], { LB: :PB }, 1])
    end

    it "does not release the cheaper interpretation early" do
      ing = ingestor
      ing.receive_prefix(sealed_prefix, :envelope)

      expect(ing.archive.rolls).to be_empty
      expect(ing.archive.open?).to be(true)
    end
  end

  describe "tail piece adjudication" do
    context "when the tail carries the second anchor and PB" do
      it "invalidates the cheaper LB reading and releases the PA reading" do
        ing = ingestor
        ing.receive_prefix(sealed_prefix, :envelope)
        archive = ing.receive_tail("CC*7~PB*END~SE~", :envelope)

        expect(archive.rolls.length).to eq(1)
        roll = archive.rolls.first
        expect(roll.fee).to eq(2)
        expect(roll.anchors).to eq([:LA, :LB])
        expect(roll.used_codes).to eq({ LA: :PA, LB: :PB })
        expect(roll.to_x12(separators)).to eq("ST*1~CC*7~PA~CC*7~PB*END~SE~")
      end
    end

    context "when the tail carries the second anchor and PA" do
      it "cannot complete either interpretation" do
        ing = ingestor
        ing.receive_prefix(sealed_prefix, :envelope)
        archive = ing.receive_tail("CC*7~PA*END~SE~", :envelope)

        expect(archive.rolls).to be_empty
      end
    end

    context "when only a legal SE remains" do
      it "releases only the cheaper single-loop reading" do
        ing = ingestor
        ing.receive_prefix(sealed_prefix, :envelope)
        archive = ing.receive_tail("SE~", :envelope)

        expect(archive.rolls.length).to eq(1)
        roll = archive.rolls.first
        expect(roll.fee).to eq(1)
        expect(roll.anchors).to eq([:LB])
        expect(roll.used_codes).to eq({ LB: :PB })
      end
    end
  end

  describe "equal-fee attributions" do
    it "keeps a readable roll per distinct attribution rather than guessing" do
      ing = ingestor(equal_fee_definition)
      ing.receive_prefix(sealed_prefix, :envelope)
      archive = ing.receive_tail("SE~", :envelope)

      expect(archive.rolls.length).to eq(2)
      expect(archive.rolls.map(&:fee).uniq).to eq([2])

      attributions = archive.rolls.map(&:anchors)
      expect(attributions).to contain_exactly([:LA], [:LB])

      # Both readings point at the same physical first CC segment.
      first_cc = archive.rolls.map do |roll|
        roll.segments.find { |segment| segment.id == :CC }.position.offset
      end
      expect(first_cc.uniq.length).to eq(1)

      # Each roll is independently readable evidence.
      expect(archive.rolls.map { |roll| roll.to_x12(separators) })
        .to contain_exactly("ST*1~CC*7~PA~SE~", "ST*1~CC*7~PB~SE~")
    end
  end

  describe "sealed prefixes and tail re-delivery" do
    it "can settle a tail whose prefix source is no longer available" do
      ing = ingestor
      ing.receive_prefix(sealed_prefix, :parked)
      expect(ing.archive.sealed_prefixes).to eq(:parked => 2)

      # The source for the sealed prefix is discarded; only the tail is new.
      archive = ing.receive_tail("SE~", :parked)
      expect(archive.rolls.length).to eq(1)
      expect(archive.sealed_prefixes).to be_empty
    end

    it "does not let one pending envelope delay an unrelated transaction" do
      pending = ingestor
      pending.receive_prefix(sealed_prefix, :parked)

      other = "ST*9~CC*7~SE~"
      other_ingestor =
        Stupidedi::Recovery::Ingestor.new(definition, worn: [],
                                          archive: pending.archive)
      archive = other_ingestor.receive(other)

      # The complete, unrelated envelope is released immediately; its single
      # anchor is attributable to either loop, so both readings are evidence.
      expect(archive.rolls.map { |roll| roll.to_x12(separators) })
        .to all(eq(other))
      expect(archive.rolls.map(&:anchors)).to contain_exactly([:LA], [:LB])

      # The still-pending envelope remains sealed and untouched.
      expect(archive.sealed_prefixes).to eq(:parked => 2)
    end
  end

  describe "deterministic archiving" do
    let(:whole_source) { sealed_prefix + "SE~" }

    it "produces the same archive from the whole source as a split receive" do
      split = ingestor(equal_fee_definition)
      split.receive_prefix(sealed_prefix, :envelope)
      split_archive = split.receive_tail("SE~", :envelope)

      whole_archive =
        Stupidedi::Recovery::Ingestor
          .new(equal_fee_definition, worn: [worn_offset], separators: separators)
          .receive(whole_source)

      expect(whole_archive.version).to eq(split_archive.version)
      expect(whole_archive.rolls.map(&:attribution))
        .to eq(split_archive.rolls.map(&:attribution))
    end

    it "publishes the same version when the same source is received twice" do
      first  = ingestor(equal_fee_definition).receive(whole_source)
      second = ingestor(equal_fee_definition).receive(whole_source)

      expect(first.version).to eq(second.version)
      expect(first.rolls.map { |r| r.to_x12(separators) })
        .to eq(second.rolls.map { |r| r.to_x12(separators) })
    end

    it "publishes exactly one archive" do
      archive = ingestor.receive(whole_source)
      expect(archive.published?).to be(true)
      expect { archive.ingest(nil) }.to raise_error(RuntimeError)
    end
  end

  describe "true positions and source byte counts" do
    it "records the original worn position and bytes actually read" do
      archive = ingestor(equal_fee_definition).receive(sealed_prefix + "SE~")
      roll = archive.rolls.first

      substitution = roll.substitutions.first
      expect(substitution.position.offset).to eq(worn_offset)
      expect(roll.segment_offsets).to eq([0, 5, worn_offset, 15])
      expect(archive.bytes_read).to eq((sealed_prefix + "SE~").bytesize)
    end

    it "reads the same byte count through a File as a String" do
      source = sealed_prefix + "SE~"
      string_archive = ingestor(equal_fee_definition).receive(source)

      Tempfile.create("recovery") do |file|
        file.write(source)
        file.flush

        io_archive =
          Stupidedi::Recovery::Ingestor
            .new(equal_fee_definition, worn: [worn_offset], separators: separators)
            .receive(File.open(file.path))

        expect(io_archive.bytes_read).to eq(string_archive.bytes_read)
        expect(io_archive.version).to eq(string_archive.version)
      end
    end
  end

  describe "large archives" do
    it "handles at least one hundred thousand segments across many envelopes" do
      # Both loop-specific segments force a single, unambiguous attribution.
      envelope = "ST*1~CC*7~PA*X~CC*7~PB*Y~SE~"
      count = (100_000.0 / envelope.count("~")).ceil
      source = envelope * count

      archive =
        Stupidedi::Recovery::Ingestor
          .new(definition, worn: [], separators: separators)
          .receive(source)

      expect(source.count("~")).to be >= 100_000
      expect(archive.rolls.length).to eq(count)
      expect(archive.bytes_read).to eq(source.bytesize)
      expect(archive.published?).to be(true)
    end
  end
end
