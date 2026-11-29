# frozen_string_literal: true

describe Kafka::Archive::Manifest do
  def manifest(data)
    described_class.new(data)
  end

  it "parses committed and aborted transactions with nested partitions" do
    parsed = manifest(
      "transactions" => [
        {
          "id" => "jia",
          "status" => "committed",
          "partitions" => { "P0" => [10], "P1" => [21] }
        },
        {
          "id" => "yi",
          "status" => "aborted",
          "partitions" => { "P1" => [20], "P2" => [30] }
        }
      ]
    )

    expect(parsed.transactions.length).to eq(2)

    jia = parsed.transaction("jia")
    expect(jia).to be_committed
    expect(jia.offsets_for(nil, 0)).to eq([10])
    expect(jia.offsets_for(nil, 1)).to eq([21])

    yi = parsed.transaction("yi")
    expect(yi).to be_aborted
    expect(yi.offsets_for(nil, 1)).to eq([20])
    expect(yi.offsets_for(nil, 2)).to eq([30])
  end

  it "understands committed/aborted/pending groupings and producer generations" do
    parsed = manifest(
      "committed_transactions" => {
        "a" => { "partitions" => { "t/0" => [[1, 2]] } }
      },
      "aborted_transactions" => {
        "b" => { "partitions" => { "t/0" => [3] } }
      },
      "pending_transactions" => {
        "c" => { "partitions" => { "t/1" => [4] } }
      },
      "producer_epochs" => {
        "t" => { 0 => 7, 1 => 8 }
      }
    )

    expect(parsed.transaction("a")).to be_committed
    expect(parsed.transaction("b")).to be_aborted
    expect(parsed.transaction("c")).to be_pending
    expect(parsed.producer_epoch_for("t", 0)).to eq(7)
    expect(parsed.producer_epoch_for("t", 1)).to eq(8)
  end

  it "exposes confirmed cleanup holes and expected records" do
    parsed = manifest(
      "transactions" => [],
      "cleanup_holes" => { "t" => { 0 => [[5, 7]] } },
      "expected_records" => { "t" => { 0 => [8, 9] } }
    )

    expect(parsed.cleanup_hole?("t", 0, 6)).to eq(true)
    expect(parsed.cleanup_hole?("t", 0, 8)).to eq(false)
    expect(parsed.expected_record?("t", 0, 9)).to eq(true)
    expect(parsed.expected_offsets_for("t", 0)).to eq([8, 9])
  end

  it "round-trips through JSON" do
    parsed = manifest(
      "transactions" => [
        { "id" => "a", "status" => "committed", "partitions" => { "t" => { 0 => [1] } } }
      ]
    )

    reloaded = described_class.new(JSON.generate(parsed.to_h))
    expect(reloaded.transaction("a").offsets_for("t", 0)).to eq([1])
  end
end

describe Kafka::Archive::Snapshot do
  it "accepts nested topic/partition maps and explicit read ranges" do
    snapshot = described_class.new(
      "partitions" => {
        "topic" => {
          0 => {
            "records" => [9, 11],
            "read_ranges" => [[9, 11]],
            "last_stable_offset" => 12
          }
        }
      }
    )

    partition = snapshot["topic", 0]
    expect(partition.records.keys).to eq([9, 11])
    expect(partition.read_range?(10)).to eq(true)
    expect(partition.stable_limit).to eq(12)
  end

  it "keeps observed offsets when read ranges are omitted" do
    snapshot = described_class.new(
      "partitions" => {
        "topic/0" => { "records" => [20, 21] }
      }
    )

    partition = snapshot["topic", 0]
    expect(partition.read_range?(20)).to eq(true)
    expect(partition.read_range?(21)).to eq(true)
    expect(partition.read_range?(22)).to eq(false)
  end
end
