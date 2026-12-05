# frozen_string_literal: true

module Rollfill
  def self.symbolize(object)
    case object
    when Hash
      object.each_with_object({}) do |(key, value), hash|
        hash[key.to_sym] = symbolize(value)
      end
    when Array
      object.map { |item| symbolize(item) }
    else
      object
    end
  end

  # JSON has no symbols, so order identifiers loaded from archive strings are
  # coerced back to the symbol identifiers used in-process.
  def self.coerce_id(value)
    value.is_a?(String) ? value.to_sym : value
  end
end

require_relative 'rollfill/origin'
require_relative 'rollfill/cell'
require_relative 'rollfill/fill_order'
require_relative 'rollfill/event'
require_relative 'rollfill/ledger'
require_relative 'rollfill/engine'
require_relative 'rollfill/materializer'
require_relative 'rollfill/lineage'
require_relative 'rollfill/index'
require_relative 'rollfill/daru_check'
require_relative 'rollfill/daru_verifier'
require_relative 'rollfill/desk'
require_relative 'rollfill/board'
