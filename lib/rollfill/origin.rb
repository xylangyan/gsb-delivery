# frozen_string_literal: true

module Rollfill
  # Root evidence of a filled cell.
  #
  # * observation      - value ultimately comes from an original measurement
  # * synthetic_zero   - zero manufactured by a fill order because no supply
  #                      value existed when that order executed (Daru's seed 0)
  class Origin
    OBSERVATION = :observation
    SYNTHETIC_ZERO = :synthetic_zero

    attr_reader :kind, :row, :order_id

    def self.observation(row)
      new(OBSERVATION, row, nil)
    end

    def self.synthetic_zero(row, order_id)
      new(SYNTHETIC_ZERO, row, order_id)
    end

    def initialize(kind, row, order_id)
      @kind = kind
      @row = row
      @order_id = order_id
      freeze
    end

    def observation?
      kind == OBSERVATION
    end

    def synthetic_zero?
      kind == SYNTHETIC_ZERO
    end

    def ==(other)
      other.is_a?(Origin) &&
        kind == other.kind &&
        row == other.row &&
        order_id == other.order_id
    end
    alias eql? ==

    def hash
      [kind, row, order_id].hash
    end

    def to_h
      {kind: kind.to_s, row: row, order_id: order_id}
    end

    def self.from_h(hash)
      new(hash[:kind].to_sym, hash[:row],
        Rollfill.coerce_id(hash[:order_id]))
    end

    def to_s
      if observation?
        "observation(row=#{row})"
      else
        "synthetic_zero(row=#{row}, order=#{order_id})"
      end
    end
    alias inspect to_s
  end
end
