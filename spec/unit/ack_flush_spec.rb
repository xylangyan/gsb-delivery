# frozen_string_literal: true

require "spec_helper"

# Frame-level broker double for the ack flush tests. It plays the part of a
# RabbitMQ broker well enough to audit exactly which unacked deliveries each
# basic.ack/basic.nack frame settles: encoded frames are decoded with the same
# framing code Bunny uses and a per-channel unacked tag set applies AMQP
# multiple semantics. No TCP broker is involved.
class AckFlushBrokerDouble
  Event = Struct.new(:channel, :method_name, :delivery_tag, :multiple, :requeue, :deleted, keyword_init: true)
  WriteError = Class.new(StandardError)

  attr_reader :events, :raw_frames, :unacked, :channels

  def initialize
    @events       = []
    @raw_frames   = []
    @unacked      = Hash.new { |hash, channel_id| hash[channel_id] = Set.new }
    @channels     = {}
    @logger       = Logger.new(IO::NULL)
    @send_count   = 0
    @failures     = {}
  end

  def logger
    @logger
  end

  def mutex_impl
    Monitor
  end

  def frame_max
    131_072
  end

  def channel_max
    2047
  end

  def register_channel(channel)
    @channels[channel.id] = channel
  end

  def open_channel(_channel)
    nil
  end

  def close_channel(channel)
    @unacked.delete(channel.id)
  end

  def open?
    true
  end

  def fail_on_send!(ordinal, error = WriteError.new("simulated broker write failure"))
    @failures[ordinal] = error
  end

  def deliver(channel_id, *tags)
    tags.flatten.each { |tag| @unacked[channel_id] << tag }
  end

  def open_channel!(channel_id = 1)
    channel = Bunny::Channel.new(self, channel_id)
    channel.open
    channel
  end

  def send_frame(frame, _signal_activity = true)
    ordinal = @send_count
    @send_count += 1

    failure = @failures[ordinal]
    raise failure if failure

    raw = frame.encode
    @raw_frames << raw

    decoded = Bunny::Framing::String::Frame.decode(raw)
    method  = decoded.decode_payload
    @events << build_event(decoded.channel, method)
  end

  def ack_events(channel_id = nil)
    @events.select { |event| event.method_name == "basic.ack" && (channel_id.nil? || event.channel == channel_id) }
  end

  def nack_events(channel_id = nil)
    @events.select { |event| event.method_name == "basic.nack" && (channel_id.nil? || event.channel == channel_id) }
  end

  private

  def build_event(channel_id, method)
    case method
    when AMQ::Protocol::Basic::Ack
      Event.new(
        channel: channel_id, method_name: "basic.ack",
        delivery_tag: method.delivery_tag, multiple: method.multiple,
        deleted: settle(channel_id, method.delivery_tag, method.multiple)
      )
    when AMQ::Protocol::Basic::Nack
      Event.new(
        channel: channel_id, method_name: "basic.nack",
        delivery_tag: method.delivery_tag, multiple: method.multiple, requeue: method.requeue,
        deleted: settle(channel_id, method.delivery_tag, method.multiple)
      )
    when AMQ::Protocol::Basic::Reject
      Event.new(
        channel: channel_id, method_name: "basic.reject",
        delivery_tag: method.delivery_tag, multiple: false, requeue: method.requeue,
        deleted: settle(channel_id, method.delivery_tag, false)
      )
    else
      Event.new(channel: channel_id, method_name: method.class.name, deleted: [])
    end
  end

  def settle(channel_id, delivery_tag, multiple)
    outstanding = @unacked[channel_id]
    if multiple
      removed = outstanding.select { |tag| tag <= delivery_tag }.sort
      removed.each { |tag| outstanding.delete(tag) }
      removed
    elsif outstanding.delete?(delivery_tag)
      [delivery_tag]
    else
      []
    end
  end
end

describe Bunny::AckFlush do
  let(:broker) { AckFlushBrokerDouble.new }
  let(:channel) { broker.open_channel!(1) }

  let(:round_a_items) do
    [
      { tag: 1, status: :success },
      { tag: 2, status: :success },
      { tag: 3, status: :pending },
      { tag: 4, status: :success },
      { tag: 5, status: :success }
    ]
  end

  describe ".plan" do
    it "coalesces the successful prefix before the unfinished tag and singles the rest" do
      frames = described_class.plan(round_a_items).frames

      expect(frames).to eq [
        Bunny::AckFlush::AckFrame.new(2, true, [1, 2]),
        Bunny::AckFlush::AckFrame.new(4, false, [4]),
        Bunny::AckFlush::AckFrame.new(5, false, [5])
      ]
    end

    it "uses one multiple frame when no item blocks the prefix" do
      frames = described_class.plan({ 1 => :success, 2 => :ok, 3 => :nacked, 4 => :done, 5 => :success }).frames

      expect(frames).to eq [Bunny::AckFlush::AckFrame.new(5, true, [1, 2, 4, 5])]
    end

    it "single-acks every success after a leading blocker" do
      frames = described_class.plan([[1, :pending], [2, :success], [3, :success]]).frames

      expect(frames).to eq [
        Bunny::AckFlush::AckFrame.new(2, false, [2]),
        Bunny::AckFlush::AckFrame.new(3, false, [3])
      ]
    end

    it "extends the merge across already settled tags up to the first blocker" do
      frames = described_class.plan([
        { tag: 1, status: :success },
        { tag: 2, status: :success },
        { tag: 3, status: :nacked },
        { tag: 4, status: :success },
        { tag: 5, status: :pending },
        { tag: 6, status: :success }
      ]).frames

      expect(frames).to eq [
        Bunny::AckFlush::AckFrame.new(4, true, [1, 2, 4]),
        Bunny::AckFlush::AckFrame.new(6, false, [6])
      ]
    end

    it "treats unknown statuses as blockers instead of crossing them" do
      frames = described_class.plan([
        { tag: 1, status: :success },
        { tag: 2, status: :something_new },
        { tag: 3, status: :success }
      ]).frames

      expect(frames.map { |frame| [frame.delivery_tag, frame.multiple] }).to eq [[1, false], [3, false]]
    end

    it "accepts hash, pair, string-token and tag-list inputs with a status map" do
      from_hash  = described_class.plan(
        "1" => "success", "2" => "SUCCESS", "3" => "unfinished", "4" => "done", "5" => "done"
      ).frames
      from_pairs = described_class.plan(
        [[1, "ok"], [2, "ok"], [3, "in_progress"], [4, "done"], [5, "done"]]
      ).frames
      from_tags  = described_class.plan([1, 2, 3, 4, 5], {
        1 => :success, 2 => :success, 3 => :pending, 4 => :success, 5 => :success
      }).frames

      expected = [
        Bunny::AckFlush::AckFrame.new(2, true, [1, 2]),
        Bunny::AckFlush::AckFrame.new(4, false, [4]),
        Bunny::AckFlush::AckFrame.new(5, false, [5])
      ]
      expect(from_hash).to eq expected
      expect(from_pairs).to eq expected
      expect(from_tags).to eq expected
    end
  end

  describe "Channel#flush_acks against the broker double" do
    before { broker.deliver(1, 1, 2, 3, 4, 5) }

    it "emits exactly three frames and audits the deliveries each frame deletes" do
      result = channel.flush_acks(round_a_items)

      expect(result).to be_successful
      expect(result.ack_positions).to eq [
        { delivery_tag: 2, multiple: true },
        { delivery_tag: 4, multiple: false },
        { delivery_tag: 5, multiple: false }
      ]

      acks = broker.ack_events
      expect(acks.map { |event| [event.channel, event.delivery_tag, event.multiple] }).to eq [
        [1, 2, true],
        [1, 4, false],
        [1, 5, false]
      ]

      expect(acks[0].deleted).to eq [1, 2]
      expect(acks[1].deleted).to eq [4]
      expect(acks[2].deleted).to eq [5]

      expect(broker.raw_frames.size).to eq 3
      expect(broker.unacked[1].to_a.sort).to eq [3]
    end

    it "supports the Channel#flush alias and keyword tag/status arguments" do
      result = channel.flush(
        tags: [1, 2, 3, 4, 5],
        statuses: { 1 => :success, 2 => :success, 3 => :pending, 4 => :success, 5 => :success }
      )

      expect(result).to be_successful
      expect(broker.ack_events.map { |event| event.delivery_tag }).to eq [2, 4, 5]
    end

    it "keeps the ordinary manual ack call working" do
      channel.ack(3)

      ack = broker.ack_events.first
      expect([ack.delivery_tag, ack.multiple]).to eq [3, false]
      expect(ack.deleted).to eq [3]
      expect(broker.unacked[1].to_a.sort).to eq [1, 2, 4, 5]
    end

    context "when tag 3 was already nacked via the ordinary API" do
      it "lets 4 and 5 join one mergeable prefix and sends a single multiple ack" do
        channel.nack(3)

        nack = broker.nack_events.first
        expect([nack.delivery_tag, nack.multiple, nack.requeue]).to eq [3, false, false]
        expect(nack.deleted).to eq [3]

        result = channel.flush_acks(
          1 => :success, 2 => :success, 3 => :nacked, 4 => :success, 5 => :success
        )

        expect(result).to be_successful
        expect(result.ack_positions).to eq [{ delivery_tag: 5, multiple: true }]

        acks = broker.ack_events
        expect(acks.size).to eq 1
        expect(acks.first.delivery_tag).to eq 5
        expect(acks.first.multiple).to be true
        expect(acks.first.deleted).to eq [1, 2, 4, 5]
        expect(broker.unacked[1]).to be_empty
      end

      it "also merges when the pre-nacked tag is omitted from the flush input" do
        channel.basic_nack(3, false, true)

        result = channel.flush_acks([
          { delivery_tag: 1, status: :success },
          { delivery_tag: 2, status: :success },
          { delivery_tag: 4, status: :success },
          { delivery_tag: 5, status: :success }
        ])

        expect(result.ack_positions).to eq [{ delivery_tag: 5, multiple: true }]
        expect(broker.ack_events.first.deleted).to eq [1, 2, 4, 5]
        expect(broker.unacked[1]).to be_empty
      end
    end

    context "when the channel fails mid-round" do
      it "returns the sent ACK positions and the uncredited ranges" do
        broker.fail_on_send!(1, AckFlushBrokerDouble::WriteError.new("connection reset by peer"))

        result = channel.flush_acks(round_a_items)

        expect(result).to be_failed
        expect(result.error).to be_a(AckFlushBrokerDouble::WriteError)
        expect(result.ack_positions).to eq [{ delivery_tag: 2, multiple: true }]
        expect(result.acked_tags).to eq [1, 2]
        expect(result.uncredited_tags).to eq [4, 5]
        expect(result.failed_ranges.map(&:to_s)).to eq ["4..5"]

        expect(broker.ack_events.map(&:delivery_tag)).to eq [2]
        expect(broker.unacked[1].to_a.sort).to eq [3, 4, 5]

        expect(result.to_h[:successful]).to be false
      end

      it "re-raises the failure when raise_on_error is requested" do
        broker.fail_on_send!(0)

        expect do
          channel.flush_acks(round_a_items, raise_on_error: true)
        end.to raise_error(AckFlushBrokerDouble::WriteError)
      end

      it "reports the whole round as uncredited when the channel is already closed" do
        channel.close

        result = channel.flush_acks(round_a_items)

        expect(result).to be_failed
        expect(result.error).to be_a(Bunny::ChannelAlreadyClosed)
        expect(result.ack_positions).to eq []
        expect(result.uncredited_tags).to eq [1, 2, 4, 5]
        expect(result.failed_ranges.map(&:to_s)).to eq ["1..2", "4..5"]
      end
    end
  end

  describe "reconnect generation isolation" do
    it "does not let an old callback ack on the new channel number range" do
      broker.deliver(1, 1, 2, 3, 4, 5)
      old_channel = broker.open_channel!(1)
      old_round   = -> { old_channel.flush_acks(round_a_items) }

      first_result = old_round.call
      expect(first_result).to be_successful
      expect(broker.ack_events(1).map(&:delivery_tag)).to eq [2, 4, 5]
      expect(broker.unacked[1].to_a.sort).to eq [3]

      old_channel.close

      new_channel = broker.open_channel!(2)
      broker.deliver(2, 1, 2, 3, 4, 5)

      events_before_old_callback = broker.events.size
      new_result = old_round.call

      expect(new_result).to be_failed
      expect(new_result.error).to be_a(Bunny::ChannelAlreadyClosed)
      expect(new_result.ack_positions).to eq []
      expect(broker.events.size).to eq events_before_old_callback
      expect(broker.ack_events(2)).to be_empty
      expect(broker.unacked[2].to_a.sort).to eq [1, 2, 3, 4, 5]

      new_channel.nack(3)
      expect(broker.nack_events(2).first.deleted).to eq [3]

      fresh = new_channel.flush_acks(
        1 => :success, 2 => :success, 3 => :nacked, 4 => :success, 5 => :success
      )

      expect(fresh).to be_successful
      new_acks = broker.ack_events(2)
      expect(new_acks.map { |event| [event.channel, event.delivery_tag, event.multiple] }).to eq [[2, 5, true]]
      expect(new_acks.first.deleted).to eq [1, 2, 4, 5]
      expect(broker.unacked[2]).to be_empty
    end

    it "isolates a brand new broker connection after close" do
      first_broker = AckFlushBrokerDouble.new
      first_channel = first_broker.open_channel!(1)
      first_broker.deliver(1, 1, 2, 3, 4, 5)
      first_channel.flush_acks(round_a_items)
      first_channel.close

      second_broker = AckFlushBrokerDouble.new
      second_channel = second_broker.open_channel!(1)
      second_broker.deliver(1, 1, 2, 3, 4, 5)

      stale_callback = -> { first_channel.flush_acks(round_a_items) }
      stale_result = stale_callback.call

      expect(stale_result).to be_failed
      expect(stale_result.error).to be_a(Bunny::ChannelAlreadyClosed)
      expect(first_broker.raw_frames.size).to eq 3
      expect(second_broker.ack_events).to be_empty

      result = second_channel.flush_acks([
        { tag: 1, status: :success }, { tag: 2, status: :success },
        { tag: 3, status: :pending }, { tag: 4, status: :success },
        { tag: 5, status: :success }
      ])
      expect(result.ack_positions).to eq [
        { delivery_tag: 2, multiple: true },
        { delivery_tag: 4, multiple: false },
        { delivery_tag: 5, multiple: false }
      ]
      expect(second_broker.unacked[1].to_a.sort).to eq [3]
    end
  end

  describe Bunny::AckBatcher do
    it "accumulates outcomes and flushes through the channel" do
      batcher = described_class.new(channel)
      batcher.add(1, :success)
      batcher << [2, :success]
      batcher.add({ tag: 3, status: :pending })
      batcher.add(4)
      batcher.add(5, :success)

      expect(batcher.size).to eq 5
      expect(batcher.plan.frames.map { |frame| [frame.delivery_tag, frame.multiple] }).to eq [
        [2, true], [4, false], [5, false]
      ]

      broker.deliver(1, 1, 2, 3, 4, 5)
      result = batcher.flush

      expect(result).to be_successful
      expect(broker.ack_events.map { |event| [event.delivery_tag, event.multiple] }).to eq [
        [2, true], [4, false], [5, false]
      ]
    end

    it "accepts items at construction and a channel at flush time" do
      batcher = described_class.new([[1, :success], [2, :success]])

      result = batcher.flush(channel)
      expect(result).to be_successful
      expect(broker.ack_events.first).to have_attributes(delivery_tag: 2, multiple: true)
    end

    it "requires a channel to flush" do
      expect { described_class.new.add(1).flush }.to raise_error(ArgumentError)
    end

    it "accepts an explicit items payload together with the channel" do
      batcher = described_class.new
      broker.deliver(1, 1, 2, 3, 4, 5)

      result = batcher.flush(channel, round_a_items)

      expect(result).to be_successful
      expect(broker.ack_events.map { |event| [event.delivery_tag, event.multiple] }).to eq [
        [2, true], [4, false], [5, false]
      ]
    end
  end
end
