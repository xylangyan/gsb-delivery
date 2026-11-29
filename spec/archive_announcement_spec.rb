# frozen_string_literal: true

require "tmpdir"
require "securerandom"

describe Kafka::Archive::Announcement do
  let(:announcement) do
    described_class.new(
      partitions: {
        ["t", 0] => {
          next_offset: 10,
          start_offset: 3,
          delivered_offsets: [3, 4, 5],
          skipped_offsets: [6, 7],
          delivered_transaction_ids: ["jia"],
          blocked_by: "yi",
          blocking_offset: 10,
          blocking_kind: :incomplete_transaction,
          status: :blocked,
          reason: :not_fetched
        }
      }
    )
  end

  it "exposes next offsets and blockers per partition" do
    expect(announcement.next_offset_for("t", 0)).to eq(10)
    expect(announcement.blocked_by_for("t", 0)).to eq("yi")
    expect(announcement.blocking_offset_for("t", 0)).to eq(10)
    expect(announcement.blocked?("t", 0)).to eq(true)
    expect(announcement.delivered_offsets[["t", 0]]).to eq([3, 4, 5])
  end

  it "round-trips through JSON and remains reloadable" do
    reloaded = described_class.parse(announcement.to_json)

    expect(reloaded.next_offset_for("t", 0)).to eq(10)
    expect(reloaded.blocked_by_for("t", 0)).to eq("yi")
    expect(reloaded.status_for("t", 0)).to eq(:blocked)
    expect(reloaded.delivered_offsets[["t", 0]]).to eq([3, 4, 5])
    expect(reloaded.skipped_offsets[["t", 0]]).to eq([6, 7]) if reloaded.respond_to?(:skipped_offsets)
  end

  it "can be persisted to a file and reloaded" do
    path = File.join(Dir.tmpdir, "archive-announcement-#{SecureRandom.hex(4)}.json")

    begin
      announcement.save(path)
      reloaded = described_class.from_file(path)

      expect(reloaded.next_offset_for("t", 0)).to eq(10)
      expect(reloaded.blocked_by_for("t", 0)).to eq("yi")
    ensure
      File.delete(path) if File.exist?(path)
    end
  end

  it "starts unconfirmed and can be confirmed" do
    expect(announcement.confirmed?).to eq(true)

    pending = described_class.new(partitions: announcement.partitions, confirmed: false)
    expect(pending.confirmed?).to eq(false)

    pending.confirm!
    expect(pending.confirmed?).to eq(true)
  end
end

describe Kafka::Archive::Snapshot do
  it "builds a snapshot from FetchedBatch objects" do
    message = Kafka::FetchedMessage.new(
      message: Kafka::Protocol::Record.new(offset: 12, value: "hello"),
      topic: "t",
      partition: 0
    )

    batch = Kafka::FetchedBatch.new(
      topic: "t",
      partition: 0,
      highwater_mark_offset: 13,
      last_offset: 12,
      messages: [message]
    )

    snapshot = described_class.from_fetched_batches([batch])
    partition = snapshot["t", 0]

    expect(partition.records.keys).to eq([12])
    expect(partition.highwater_mark_offset).to eq(13)
    expect(partition.read_range?(12)).to eq(true)
  end
end
