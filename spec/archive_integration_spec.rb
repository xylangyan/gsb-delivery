# frozen_string_literal: true

describe "Kafka::Archive integration" do
  def fetched_partition(messages, aborted_transactions: [])
    Kafka::Protocol::FetchResponse::FetchedPartition.new(
      partition: 0,
      error_code: 0,
      highwater_mark_offset: messages.map(&:last_offset).max.to_i + 1,
      last_stable_offset: messages.map(&:last_offset).max.to_i + 1,
      aborted_transactions: aborted_transactions,
      messages: messages
    )
  end

  def batch(records:, producer_id:, producer_epoch: 1, in_transaction: true, control: false)
    Kafka::Protocol::RecordBatch.new(
      first_offset: records.first.offset,
      last_offset_delta: records.length - 1,
      producer_id: producer_id,
      producer_epoch: producer_epoch,
      in_transaction: in_transaction,
      is_control_batch: control,
      records: records
    )
  end

  def record(offset, value, control: false, key: nil)
    Kafka::Protocol::Record.new(
      offset: offset,
      value: value,
      key: key,
      is_control_record: control
    )
  end

  it "marks aborted batches visible through the controlled fetch as non-product" do
    aborted_batch = batch(
      producer_id: 5,
      records: [record(10, "aborted 1"), record(11, "aborted 2")]
    )
    abort_marker = batch(
      producer_id: 5,
      control: true,
      records: [record(12, nil, control: true, key: "\x00\x00\x00\x00")]
    )
    committed_batch = batch(
      producer_id: 6,
      records: [record(13, "kept")]
    )

    fetched = fetched_partition(
      [aborted_batch, abort_marker, committed_batch],
      aborted_transactions: [
        Kafka::Protocol::FetchResponse::AbortedTransaction.new(producer_id: 5, first_offset: 10)
      ]
    )

    snapshot = Kafka::Archive::Snapshot.from_fetched_partitions("t" => fetched)
    partition = snapshot["t", 0]

    expect(partition.records[10].aborted?).to eq(true)
    expect(partition.records[11].aborted?).to eq(true)
    expect(partition.records[12].control_record?).to eq(true)
    expect(partition.records[13].aborted?).to eq(false)
  end

  it "does not carry an abort past the abort marker for the same producer" do
    aborted_batch = batch(
      producer_id: 5,
      records: [record(10, "aborted")]
    )
    abort_marker = batch(
      producer_id: 5,
      control: true,
      records: [record(11, nil, control: true, key: "\x00\x00\x00\x00")]
    )
    later_batch = batch(
      producer_id: 5,
      records: [record(12, "next transaction")]
    )

    fetched = fetched_partition(
      [aborted_batch, abort_marker, later_batch],
      aborted_transactions: [
        Kafka::Protocol::FetchResponse::AbortedTransaction.new(producer_id: 5, first_offset: 10)
      ]
    )

    snapshot = Kafka::Archive::Snapshot.from_fetched_partitions("t" => fetched)
    partition = snapshot["t", 0]

    expect(partition.records[10].aborted?).to eq(true)
    expect(partition.records[12].aborted?).to eq(false)
  end

  it "delivers a complete committed transaction from raw fetch metadata" do
    jia = batch(
      producer_id: 9,
      records: [record(10, "shipment")]
    )

    snapshot = Kafka::Archive::Snapshot.from_fetched_partitions(
      "t" => fetched_partition([jia])
    )

    announcement = Kafka::Archive.reconcile(
      manifest: {
        "transactions" => [
          {
            "id" => "jia",
            "status" => "committed",
            "producer_id" => 9,
            "producer_epoch" => 1,
            "partitions" => { "t" => { 0 => [10] } }
          }
        ]
      },
      snapshot: snapshot
    )

    entry = announcement["t", 0]
    expect(entry.delivered_offsets).to eq([10])
    expect(entry.next_offset).to eq(11)
  end

  it "marks a transactional record that was read past as needing verification" do
    snapshot = Kafka::Archive::Snapshot.new(
      "partitions" => {
        "t" => {
          "records" => [10],
          "read_ranges" => [[9, 11]],
          "last_stable_offset" => 12
        }
      }
    )

    announcement = Kafka::Archive.reconcile(
      manifest: {
        "transactions" => [
          {
            "id" => "half",
            "status" => "committed",
            "partitions" => { "t" => { 0 => [10, 11] } }
          }
        ]
      },
      snapshot: snapshot
    )

    entry = announcement["t", 0]
    expect(entry.next_offset).to eq(10)
    expect(entry.status).to eq(:needs_verification)
    expect(entry.reason).to eq(:needs_verification)
  end
end
