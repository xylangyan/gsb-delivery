# frozen_string_literal: true

module Rollfill
  # Append-only ledger event. Sequence numbers start at 1 and never repeat.
  class Event
    attr_reader :seq, :type, :payload

    TYPES = %i[approve withdraw reapprove observation].freeze

    def initialize(seq, type, payload)
      raise ArgumentError, "unknown event type #{type.inspect}" unless
        TYPES.include?(type)

      @seq = seq
      @type = type
      @payload = payload
      freeze
    end

    def order_id
      payload[:order_id]
    end

    def to_h
      {seq: seq, type: type.to_s, payload: payload}
    end

    def self.from_h(hash)
      new(
        hash[:seq],
        hash[:type].to_sym,
        Rollfill.symbolize(hash[:payload])
      )
    end
  end
end
