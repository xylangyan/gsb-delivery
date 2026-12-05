# -*- coding: utf-8 -*-
# frozen_string_literal: true
require "spec_helper"

# A stand-in transport that records outbound AMQP frames on the local machine
# instead of opening a socket. The real Bunny::Session and Bunny::Channel drive
# it, so these examples exercise the production bind/unbind/recovery code paths
# without talking to an external broker.
class TopologyBindingRecoveryFakeTransport
  attr_reader :written, :host, :port, :write_timeout

  def initialize
    @written = []
    @host = "127.0.0.1"
    @port = 65_534
    @write_timeout = 10.0
  end

  def open?
    true
  end

  def write(data)
    @written << data
    data.bytesize
  end
  alias write_without_timeout write

  def close
  end

  def uses_tls?
    false
  end
  alias uses_ssl? uses_tls?
end

# Minimal decoder for the queue.bind/queue.unbind request bodies Bunny sends.
# amq-protocol only implements encoding for these methods, so the fake channel
# parses the fields it has to verify (queue, exchange, routing key, arguments).
module TopologyBindingWireDecoder
  module_function

  def shortstr(data, offset)
    length = data.byteslice(offset, 1).unpack1("C")
    [data.byteslice(offset + 1, length), offset + 1 + length]
  end

  # @param data [String] full AMQP frame
  # @return [Hash]
  def decode_queue_frame(data)
    _type, _channel, size = AMQ::Protocol::Frame.decode_header(data.byteslice(0, 7))
    payload = data.byteslice(7, size)
    _class_id, method_id = payload.byteslice(0, 4).unpack("n2")

    offset = 6 # class id, method id, reserved ticket
    queue, offset = shortstr(payload, offset)
    exchange, offset = shortstr(payload, offset)
    routing_key, offset = shortstr(payload, offset)

    rest = payload.byteslice(offset..-1)
    # queue.bind carries a nowait octet before the arguments table,
    # queue.unbind goes straight to the table
    rest = rest.byteslice(1..-1) if method_id == 20
    arguments = AMQ::Protocol::Table.decode(rest)

    {
      method: (method_id == 20 ? :bind : :unbind),
      queue: queue,
      exchange: exchange,
      routing_key: routing_key,
      arguments: arguments
    }
  end
end

describe Bunny::Session, "queue binding recovery against a local fake channel" do
  CHANNEL_ID = 1
  EXCHANGE = "bunny.recovery.exchange"
  ROUTING_KEY = "bunny.recovery.route"

  let(:logger) { Logger.new(IO::NULL) }
  let(:session) do
    Bunny.new(threaded: true,
              automatically_recover: false,
              continuation_timeout: 5_000,
              logger: logger)
  end
  let(:transport) { TopologyBindingRecoveryFakeTransport.new }
  let(:channel) { Bunny::Channel.new(session, CHANNEL_ID) }
  let(:registry) { session.topology_registry }

  before do
    session.instance_variable_set(:@transport, transport)
    session.instance_variable_set(:@status, :open)
    channel.recovery_completed!
  end

  def blue_args(color = "blue")
    {"x-match" => "all", "color" => [color]}
  end

  def green_args
    {"x-match" => "all", "color" => ["green"]}
  end

  def await_frame(previous_count)
    deadline = Time.now + 5
    sleep 0.01 until transport.written.size > previous_count || Time.now > deadline
    raise "expected another outbound frame, got #{transport.written.size}" unless transport.written.size > previous_count
  end

  # Snapshots the frame count before starting the blocking RPC so the wait
  # cannot miss a frame the new thread writes immediately.
  def rpc
    previous_count = transport.written.size
    thread = Thread.new { yield }
    await_frame(previous_count)
    thread
  end

  def join!(thread)
    thread.join(5) or raise "blocking channel operation did not return"
  end

  def deliver(method)
    session.handle_frame(CHANNEL_ID, method)
  end

  def bind_ok!
    deliver(AMQ::Protocol::Queue::BindOk.new)
  end

  def unbind_ok!
    deliver(AMQ::Protocol::Queue::UnbindOk.new)
  end

  def last_wire_request
    TopologyBindingWireDecoder.decode_queue_frame(transport.written.last)
  end

  def confirmed_bindings
    registry.queue_bindings.map do |binding|
      {
        queue: binding.destination,
        exchange: binding.source,
        routing_key: binding.routing_key,
        arguments: binding.arguments
      }
    end
  end

  def find_confirmed(queue, arguments)
    registry.queue_bindings.find do |binding|
      binding.destination == queue && binding.arguments == arguments
    end
  end

  # Mirrors what the connection recovery orchestration does for a reopened
  # transport: the registry starts a new binding generation and the channel
  # drops the operations that never got a reply on the previous connection.
  def simulate_connection_reopen!
    session.advance_binding_generation!
    channel.clear_pending_binding_operations!
  end

  def rename_recorded_queue(old_name, new_name)
    recorded_queue = registry.queues.fetch(old_name)
    allow(channel).to receive(:queue_declare)
      .and_return(AMQ::Protocol::Queue::DeclareOk.new(new_name, 0, 0))
    session.recover_queue(recorded_queue)
  end

  # Topology recovery replays a recorded binding without re-recording it.
  def replay_recovery_binding(arguments)
    binding = registry.queue_bindings.find { |rb| rb.arguments == arguments }
    rpc { session.recover_queue_binding(binding) }
  end

  it "records a confirmed binding with the original arguments after the caller mutates its Hash" do
    caller_arguments = blue_args
    bind_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: caller_arguments)
    end

    expect(last_wire_request).to eq(
      method: :bind,
      queue: "q1",
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: blue_args
    )

    # the nested array is reused and changed before the acknowledgement arrives
    caller_arguments["color"] = ["red"]

    bind_ok!
    join!(bind_thread)

    expect(find_confirmed("q1", blue_args)).not_to be_nil
    expect(find_confirmed("q1", blue_args("red"))).to be_nil
    expect(registry.pending_binding_operations).to be_empty
    # the caller-owned Hash is left exactly as the caller changed it
    expect(caller_arguments["color"]).to eq(["red"])
  end

  it "keeps two same-route bindings that only differ in arguments and finds each on unbind" do
    blue_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    bind_ok!
    join!(blue_thread)

    green_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: green_args)
    end
    expect(last_wire_request[:arguments]).to eq(green_args)
    bind_ok!
    join!(green_thread)

    expect(confirmed_bindings.map { |b| b[:arguments] }).to contain_exactly(blue_args, green_args)

    # a fresh, caller-owned Hash with the original values must still locate the record
    unbind_thread = rpc do
      channel.queue_unbind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args.dup)
    end

    expect(last_wire_request).to eq(
      method: :unbind,
      queue: "q1",
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: blue_args
    )

    unbind_ok!
    join!(unbind_thread)

    expect(confirmed_bindings.map { |b| b[:arguments] }).to eq([green_args])
  end

  it "does not let a late acknowledgement from the previous connection roll back recovered state" do
    session.record_queue_with(channel, "q1", true, false, false, false, {})

    blue_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    bind_ok!
    join!(blue_thread)

    green_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: green_args)
    end
    bind_ok!
    join!(green_thread)

    # the connection drops and the server hands the auto-named queue a new name
    simulate_connection_reopen!
    rename_recorded_queue("q1", "q2")

    expect(confirmed_bindings.map { |b| b[:queue] }).to contain_exactly("q2", "q2")

    # topology recovery replays both bindings on q2 without re-recording them
    green_recovery = replay_recovery_binding(green_args)
    expect(last_wire_request[:queue]).to eq("q2")
    bind_ok!
    join!(green_recovery)

    blue_recovery = replay_recovery_binding(blue_args)
    expect(last_wire_request[:queue]).to eq("q2")
    bind_ok!
    join!(blue_recovery)

    # an operator removes blue using brand-new arguments
    unbind_thread = rpc do
      channel.queue_unbind("q2", EXCHANGE, routing_key: ROUTING_KEY,
                           arguments: {"x-match" => "all", "color" => ["blue"]})
    end
    expect(last_wire_request[:method]).to eq(:unbind)
    expect(last_wire_request[:arguments]).to eq(blue_args)

    # a BindOk left over from q1 belongs to the old generation and is a no-op
    stale_q1_bind = Bunny::BindingOperation.new(
      9_001, :bind, :queue,
      Bunny::RecordedQueueBinding.new(channel)
        .with_source(EXCHANGE)
        .with_destination("q1")
        .with_routing_key(ROUTING_KEY)
        .with_arguments(blue_args),
      registry.binding_generation - 1
    )
    expect(session.complete_binding_operation(stale_q1_bind)).to be(false)
    expect(find_confirmed("q1", blue_args)).to be_nil

    unbind_ok!
    join!(unbind_thread)

    expect(confirmed_bindings).to contain_exactly(
      queue: "q2",
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: green_args
    )

    # the connection drops a second time, only green is still recorded
    simulate_connection_reopen!
    rename_recorded_queue("q2", "q3")

    expect(confirmed_bindings).to contain_exactly(
      queue: "q3",
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: green_args
    )

    # another stale q2 confirmation can neither add blue back nor touch green
    stale_q2_unbind = Bunny::BindingOperation.new(
      9_002, :unbind, :queue,
      Bunny::RecordedQueueBinding.new(channel)
        .with_source(EXCHANGE)
        .with_destination("q2")
        .with_routing_key(ROUTING_KEY)
        .with_arguments(green_args),
      registry.binding_generation - 1
    )
    expect(session.complete_binding_operation(stale_q2_unbind)).to be(false)
    expect(find_confirmed("q3", green_args)).not_to be_nil

    # explicitly re-register blue on q3
    new_blue_thread = rpc do
      channel.queue_bind("q3", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    expect(last_wire_request[:queue]).to eq("q3")
    bind_ok!
    join!(new_blue_thread)

    # the stale unbind from q2 still cannot remove the freshly confirmed blue on q3
    expect(session.complete_binding_operation(stale_q2_unbind)).to be(false)
    expect(find_confirmed("q3", blue_args)).not_to be_nil
    expect(find_confirmed("q3", green_args)).not_to be_nil
  end

  it "treats a stale previous-connection acknowledgement the same in either legal reply order" do
    session.record_queue_with(channel, "q1", true, false, false, false, {})

    # blue is recorded and confirmed; a second blue bind is still in flight when
    # the connection drops, so its late BindOk is the "previous connection" reply
    confirmed_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    bind_ok!
    join!(confirmed_thread)

    in_flight_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    stale_operation = registry.pending_binding_operations.first
    expect(stale_operation).to be_pending

    # the transport dies before the in-flight BindOk arrives
    simulate_connection_reopen!
    rename_recorded_queue("q1", "q2")
    expect(stale_operation).to be_stale
    in_flight_thread.kill
    in_flight_thread.join(2)

    # the late q1 reply can arrive before or after the q2 replies and must be a
    # no-op either way; only current-generation operations change the registry
    [
      ->(q2_bind, q2_unbind) { [stale_operation, q2_bind, q2_unbind] },
      ->(q2_bind, q2_unbind) { [q2_bind, stale_operation, q2_unbind] }
    ].each do |ordering|
      q2_bind = registry.register_queue_binding_operation(:bind, channel, EXCHANGE, "q2", ROUTING_KEY, blue_args)
      q2_unbind = registry.register_queue_binding_operation(:unbind, channel, EXCHANGE, "q2", ROUTING_KEY, blue_args)

      ordering.call(q2_bind, q2_unbind).each do |operation|
        session.complete_binding_operation(operation)
      end

      expect(stale_operation).to be_stale
      expect(q2_bind).to be_confirmed
      expect(q2_unbind).to be_confirmed
      # the stale q1 reply never re-created q1 and the q2 unbind removed blue
      expect(find_confirmed("q1", blue_args)).to be_nil
      expect(find_confirmed("q2", blue_args)).to be_nil
    end
  end

  it "keeps an unconfirmed unbind pending and retains the binding for the next recovery" do
    bind_thread = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: green_args)
    end
    bind_ok!
    join!(bind_thread)

    unbind_thread = rpc do
      channel.queue_unbind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: green_args)
    end

    pending = registry.pending_binding_operations
    expect(pending.size).to eq(1)
    operation = pending.first
    expect(operation).to be_unbind
    expect(operation).to be_pending
    expect(operation).not_to be_confirmed
    # the binding is still confirmed, so recovery still has a record of it
    expect(find_confirmed("q1", green_args)).not_to be_nil

    # connection lost before queue.unbind-ok ever arrives
    simulate_connection_reopen!

    expect(operation).to be_stale
    expect(operation).not_to be_confirmed
    expect(registry.pending_binding_operations).to be_empty
    expect(find_confirmed("q1", green_args)).not_to be_nil

    # a late unbind-ok with no tracked operation cannot release the binding
    expect { unbind_ok! }.not_to(change { registry.queue_bindings.size })
    expect(find_confirmed("q1", green_args)).not_to be_nil

    unbind_thread.kill
    unbind_thread.join(2)

    # the next recovery round replays the still-recorded binding on the wire
    recovery_thread = replay_recovery_binding(green_args)
    expect(last_wire_request).to eq(
      method: :bind,
      queue: "q1",
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: green_args
    )
    bind_ok!
    join!(recovery_thread)
  end

  it "leaves a client-named queue and its bindings untouched by connection generations" do
    fixed_name = "bunny.recovery.fixed-queue"
    session.record_queue_with(channel, fixed_name, false, true, false, false, {})

    bind_thread = rpc do
      channel.queue_bind(fixed_name, EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    bind_ok!
    join!(bind_thread)

    recorded_queue = registry.queues.fetch(fixed_name)
    expect(recorded_queue.name_to_use_for_recovery).to eq(fixed_name)
    expect(recorded_queue).not_to be_server_named

    2.times { simulate_connection_reopen! }

    expect(registry.queues.keys).to eq([fixed_name])
    expect(confirmed_bindings).to contain_exactly(
      queue: fixed_name,
      exchange: EXCHANGE,
      routing_key: ROUTING_KEY,
      arguments: blue_args
    )

    recovery_thread = replay_recovery_binding(blue_args)
    expect(last_wire_request[:queue]).to eq(fixed_name)
    expect(last_wire_request[:arguments]).to eq(blue_args)
    bind_ok!
    join!(recovery_thread)
  end

  it "tracks exchange-to-exchange bind/unbind on the same generation-aware ledger" do
    source = "bunny.recovery.source"
    destination = "bunny.recovery.destination"
    session.record_exchange_with(channel, source, :fanout, true, false, {})
    session.record_exchange_with(channel, destination, :fanout, true, false, {})

    bind_thread = rpc do
      channel.exchange_bind(source, destination, routing_key: ROUTING_KEY, arguments: green_args)
    end
    session.handle_frame(CHANNEL_ID, AMQ::Protocol::Exchange::BindOk.new)
    join!(bind_thread)

    recorded = registry.exchange_bindings
    expect(recorded.size).to eq(1)
    expect(recorded.first.source).to eq(source)
    expect(recorded.first.destination).to eq(destination)
    expect(recorded.first.arguments).to eq(green_args)

    # a late previous-generation exchange acknowledgement cannot touch the binding
    simulate_connection_reopen!
    stale = Bunny::BindingOperation.new(
      9_100, :unbind, :exchange,
      Bunny::RecordedExchangeBinding.new(channel)
        .with_source(source)
        .with_destination(destination)
        .with_routing_key(ROUTING_KEY)
        .with_arguments(green_args),
      registry.binding_generation - 1
    )
    expect(session.complete_binding_operation(stale)).to be(false)
    expect(registry.exchange_bindings.size).to eq(1)

    unbind_thread = rpc do
      channel.exchange_unbind(source, destination, routing_key: ROUTING_KEY, arguments: green_args.dup)
    end
    session.handle_frame(CHANNEL_ID, AMQ::Protocol::Exchange::UnbindOk.new)
    join!(unbind_thread)

    expect(registry.exchange_bindings).to be_empty
    expect(registry.pending_binding_operations).to be_empty
  end

  it "fails in-flight operations when only the channel is reopened on the same connection" do
    generation_before = registry.binding_generation

    in_flight = rpc do
      channel.queue_bind("q1", EXCHANGE, routing_key: ROUTING_KEY, arguments: blue_args)
    end
    operation = registry.pending_binding_operations.first
    expect(operation).to be_pending

    # the channel (not the connection) goes away before the acknowledgement
    channel.connection_closed!
    channel.recover_from_network_failure

    # no connection generation bump, yet the pending request is failed and gone
    expect(registry.binding_generation).to eq(generation_before)
    expect(operation).to be_failed
    expect(registry.pending_binding_operations).to be_empty
    # an unconfirmed bind never made it into the confirmed recovery set
    expect(registry.queue_bindings).to be_empty

    in_flight.kill
    in_flight.join(2)
  end
end

describe Bunny::BindingOperation do
  it "starts pending and a different-generation confirmation cannot apply it" do
    registry = Bunny::TopologyRegistry.new
    operation = registry.register_queue_binding_operation(:bind, nil, "ex", "q", "rk",
                                                          {"x-match" => "all", "color" => ["blue"]})

    expect(operation).to be_pending
    expect(operation.generation).to eq(registry.binding_generation)

    registry.advance_binding_generation!
    expect(registry.complete_binding_operation(operation)).to be(false)
    expect(operation).to be_stale
    expect(registry.queue_bindings).to be_empty
  end

  it "deep-copies nested arguments so later caller mutations cannot change the record" do
    registry = Bunny::TopologyRegistry.new
    arguments = {"x-match" => "all", "color" => ["blue"], "nested" => {"keep" => ["one"]}}

    operation = registry.register_queue_binding_operation(:bind, nil, "ex", "q", "rk", arguments)
    arguments["color"] = ["red"]
    arguments["nested"]["keep"] << "two"

    expect(registry.complete_binding_operation(operation)).to be(true)
    recorded = registry.queue_bindings.first
    expect(recorded.arguments).to eq(
      "x-match" => "all",
      "color" => ["blue"],
      "nested" => {"keep" => ["one"]}
    )
  end
end
