# frozen_string_literal: true

module Rollfill
  # The fill order that currently wrote a cell, paired with the event sequence
  # at which it executed.
  Writer = Struct.new(:order_id, :seq) do
    def to_h
      {order_id: order_id, seq: seq}
    end

    def self.from_h(hash)
      new(Rollfill.coerce_id(hash[:order_id]), hash[:seq])
    end
  end

  # One materialized, non-missing cell.
  #
  # A cell is never overwritten by a fill order once filled: later orders only
  # read it as carry. An original observation can replace it, which clears the
  # writer. Historical writes stay available in the row history.
  #
  # +chain+ is the list of fill orders the supplied value actually passed
  # through, ending with the writer (empty for a direct observation).
  class Cell
    attr_reader :row, :value, :origin, :writer, :chain

    def initialize(row, value, origin, writer = nil, chain = [])
      @row = row
      @value = value
      @origin = origin
      @writer = writer
      @chain = chain.dup.freeze
      freeze
    end

    def observation?
      origin.observation?
    end

    def synthetic_zero?
      origin.synthetic_zero?
    end

    def ==(other)
      other.is_a?(Cell) &&
        row == other.row &&
        value == other.value &&
        origin == other.origin &&
        writer == other.writer &&
        chain == other.chain
    end
    alias eql? ==

    def hash
      [row, value, origin, writer, chain].hash
    end

    def to_h
      {
        row: row,
        value: value,
        origin: origin.to_h,
        writer: writer&.to_h,
        chain: chain
      }
    end

    def self.from_h(hash)
      new(
        hash[:row],
        hash[:value],
        Origin.from_h(hash[:origin]),
        hash[:writer] && Writer.from_h(hash[:writer]),
        (hash[:chain] || []).map { |order_id| Rollfill.coerce_id(order_id) }
      )
    end

    def to_s
      source = writer ? "via #{writer.order_id}@#{writer.seq}" : 'direct'
      "#{value} [#{origin}; #{source}; chain=#{chain.join('>')}]"
    end
    alias inspect to_s
  end

  # One entry in a row's write history (the click-through lineage).
  # +order_id+ is nil for an original-observation write.
  Write = Struct.new(:seq, :order_id, :value, :origin, :chain) do
    def observation?
      order_id.nil?
    end

    def to_h
      {
        seq: seq,
        order_id: order_id,
        value: value,
        origin: origin.to_h,
        chain: chain
      }
    end

    def self.from_h(hash)
      new(
        hash[:seq],
        Rollfill.coerce_id(hash[:order_id]),
        hash[:value],
        Origin.from_h(hash[:origin]),
        (hash[:chain] || []).map { |order_id| Rollfill.coerce_id(order_id) }
      )
    end
  end
end
