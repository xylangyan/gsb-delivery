# frozen_string_literal: true

require "kafka"

# A local stand-in for a Kafka broker used by the archive fetch scenarios.
#
# The broker owns the segments it currently leads. Each segment has an upper
# bound (the largest body it may return for that partition in a round) and an
# actual body size that is only revealed when the response is delivered.
#
# Requests and deliveries are logged separately: a request is recorded when
# the client registers its max_bytes, while the body bytes only show up on
# delivery. That keeps late responses and partial reads reconcilable.
class LocalBroker
  Request = Struct.new(:round, :key, :segment_id, :max_bytes, :bytes, :kind, keyword_init: true)
  Delivery = Struct.new(:request_round, :delivery_round, :key, :segment_id, :bytes, :kind, keyword_init: true)

  attr_reader :id, :requests, :deliveries

  def initialize(id)
    @id = id
    @segments = Hash.new { |topics, key| topics[key] = {} }
    @requests = []
    @deliveries = []
  end

  # Loads a segment. When +actual_bytes+ is known up front (e.g. Q's first
  # batch, whose compressed size comes from a known list) it defaults the
  # upper bound to the actual size. For R-style partitions the caller passes
  # a larger +upper_bound+ and keeps +actual_bytes+ hidden until delivery.
  def load_segment(key, segment_id, actual_bytes:, upper_bound: actual_bytes)
    @segments[key][segment_id] = {
      actual_bytes: actual_bytes,
      upper_bound: upper_bound,
    }
  end

  def upper_bound_for(key, segment_id)
    segment!(key, segment_id).fetch(:upper_bound)
  end

  def actual_bytes_for(key, segment_id)
    segment!(key, segment_id).fetch(:actual_bytes)
  end

  # Records the max_bytes request at registration time, before any body byte
  # has been read.
  def record_request(round, key, segment_id, max_bytes)
    @requests << Request.new(
      round: round,
      key: key,
      segment_id: segment_id,
      max_bytes: max_bytes,
      bytes: 0,
      kind: :pending
    )
  end

  # Delivers the segment body, capped by the max_bytes the client asked for.
  # Re-delivery of the same segment is allowed: duplicates still occupy the
  # link and therefore get logged like any other request.
  def deliver(key, segment_id, max_bytes, request_round:, delivery_round:)
    bytes = [actual_bytes_for(key, segment_id), max_bytes].min
    log_delivery(request_round, delivery_round, key, segment_id, bytes, :full)
    bytes
  end

  # Simulates a connection that dropped after only +bytes_read+ body bytes.
  def deliver_partial(key, segment_id, max_bytes, bytes_read, request_round:, delivery_round:)
    available = [actual_bytes_for(key, segment_id), max_bytes].min
    bytes = [bytes_read, available].min
    log_delivery(request_round, delivery_round, key, segment_id, bytes, :partial)
    bytes
  end

  def requests_for(round)
    @requests.select { |request| request.round == round }
  end

  def requested_bytes_for(round)
    requests_for(round).sum(&:max_bytes)
  end

  def deliveries_for_round(round)
    @deliveries.select { |delivery| delivery.delivery_round == round }
  end

  def delivered_bytes_for(round)
    deliveries_for_round(round).sum(&:bytes)
  end

  private

  def segment!(key, segment_id)
    @segments.fetch(key).fetch(segment_id)
  rescue KeyError
    raise ArgumentError, "broker #{@id.inspect} has no segment #{segment_id} for #{key.inspect}"
  end

  def log_delivery(request_round, delivery_round, key, segment_id, bytes, kind)
    @deliveries << Delivery.new(
      request_round: request_round,
      delivery_round: delivery_round,
      key: key,
      segment_id: segment_id,
      bytes: bytes,
      kind: kind
    )

    open_request = @requests.reverse.find do |request|
      request.key == key && request.segment_id == segment_id && request.kind == :pending
    end
    if open_request
      open_request.bytes += bytes
      open_request.kind = kind
    end
  end
end
