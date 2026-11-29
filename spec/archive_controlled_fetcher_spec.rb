# frozen_string_literal: true

describe Kafka::Archive::ControlledFetcher do
  let(:logger) { LOGGER }
  let(:cluster) { double(:cluster) }
  let(:broker) { double(:broker) }
  let(:fetcher) do
    described_class.new(
      cluster: cluster,
      logger: logger,
      min_bytes: 0,
      max_bytes: 1024,
      max_wait_time: 0,
      max_bytes_per_partition: 512
    )
  end

  let(:record_batch) do
    Kafka::Protocol::RecordBatch.new(
      first_offset: 10,
      last_offset_delta: 1,
      producer_id: 7,
      producer_epoch: 2,
      in_transaction: true,
      records: [
        Kafka::Protocol::Record.new(offset: 10, value: "a"),
        Kafka::Protocol::Record.new(offset: 11, value: "b")
      ]
    )
  end

  let(:fetched_partition) do
    Kafka::Protocol::FetchResponse::FetchedPartition.new(
      partition: 0,
      error_code: 0,
      highwater_mark_offset: 12,
      last_stable_offset: 12,
      aborted_transactions: [],
      messages: [record_batch]
    )
  end

  before do
    allow(cluster).to receive(:add_target_topics)
    allow(cluster).to receive(:refresh_metadata_if_necessary!)
    allow(cluster).to receive(:get_leader).and_return(broker)

    response = Kafka::Protocol::FetchResponse.new(
      topics: [
        Kafka::Protocol::FetchResponse::FetchedTopic.new(
          name: "t",
          partitions: [fetched_partition]
        )
      ]
    )

    allow(broker).to receive(:fetch_messages).and_return(response)
  end

  it "uses a controlled fetch that keeps transactional records visible" do
    result = fetcher.fetch("t" => { 0 => 10 })
    partition = result.snapshot["t", 0]

    expect(partition).not_to be_nil
    expect(partition.records.keys).to eq([10, 11])
    expect(partition.records[10].producer_id).to eq(7)
    expect(partition.records[10].producer_epoch).to eq(2)
    expect(partition.records[10].in_transaction?).to eq(true)
  end

  it "passes the requested offset and per-partition byte limit to the broker" do
    expect(broker).to receive(:fetch_messages) do |options|
      per_partition = options[:topics].fetch("t").fetch(0)
      expect(per_partition[:fetch_offset]).to eq(10)
      expect(per_partition[:max_bytes]).to eq(512)

      Kafka::Protocol::FetchResponse.new(
        topics: [
          Kafka::Protocol::FetchResponse::FetchedTopic.new(
            name: "t",
            partitions: [fetched_partition]
          )
        ]
      )
    end

    fetcher.fetch("t" => { 0 => 10 })
  end

  it "does not change the normal fetch message path" do
    allow(cluster).to receive(:refresh_metadata_if_necessary!)

    expect(Kafka::FetchedBatchGenerator).not_to receive(:new)
    fetcher.fetch([{ topic: "t", partition: 0, offset: 10 }])
  end

  it "resolves symbolic offsets through the cluster" do
    allow(cluster).to receive(:resolve_offset).with("t", 0, :earliest).and_return(10)

    result = fetcher.fetch("t" => { 0 => :earliest })
    expect(result.snapshot["t", 0]).not_to be_nil
  end
end
