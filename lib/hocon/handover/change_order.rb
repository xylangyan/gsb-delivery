# frozen_string_literal: true

require 'set'
require 'hocon/handover/errors'

module Hocon
  module Handover
    # One approved line on a change order (签单的一项).
    #
    # kind:
    #   :transition - may override the outgoing station of stage +ref+ with one
    #                 of the +allowed+ stage names (or TERMINAL)
    #   :ordinal    - may assign the manifest ordinal used for stage +ref+ to
    #                 one of the +allowed+ integer values
    #
    # A line is adopted at most once and, when adopted, incurs +fee+ exactly
    # once regardless of how many stations the resulting release is reopened
    # against.
    ChangeItem = Struct.new(:id, :kind, :ref, :allowed, :fee, keyword_init: true)

    class ChangeOrder
      attr_reader :items

      def initialize(items = [])
        @items = items.map { |raw| coerce(raw) }
        validate!
        @by_id = {}
        @items.each { |item| @by_id[item.id] = item }
      end

      def [](id)
        @by_id.fetch(id)
      rescue KeyError
        raise ChangeOrderError, "unknown change item #{id.inspect}"
      end

      def transition_items_for(stage_name)
        @items.select { |i| i.kind == :transition && i.ref == stage_name }
      end

      def ordinal_items_for(stage_name)
        @items.select { |i| i.kind == :ordinal && i.ref == stage_name }
      end

      private

      def coerce(raw)
        return raw if raw.is_a?(ChangeItem)

        kind = (raw[:kind] || raw['kind']).to_sym
        allowed = raw[:allowed] || raw['allowed']
        raise ChangeOrderError, "change item needs allowed values" if allowed.nil? || allowed.empty?

        ChangeItem.new(
          id: raw[:id] || raw['id'],
          kind: kind,
          ref: raw[:ref] || raw['ref'],
          allowed: Array(allowed).dup,
          fee: numeric_fee(raw[:fee] || raw['fee'], raw[:id] || raw['id'])
        )
      end

      def numeric_fee(value, id)
        fee = Float(value)
        raise ChangeOrderError, "change item #{id.inspect} fee cannot be negative" if fee.negative?

        fee
      rescue ArgumentError, TypeError
        raise ChangeOrderError, "change item #{id.inspect} has non-numeric fee #{value.inspect}"
      end

      def validate!
        ids = Set.new
        @items.each do |item|
          if item.id.nil? || item.id.to_s.empty?
            raise ChangeOrderError, "every change item needs an id"
          end
          unless %i[transition ordinal].include?(item.kind)
            raise ChangeOrderError,
                  "change item #{item.id.inspect} has unknown kind #{item.kind.inspect}"
          end
          if item.ref.nil? || item.ref.to_s.empty?
            raise ChangeOrderError, "change item #{item.id.inspect} needs a ref stage"
          end
          if ids.include?(item.id)
            raise ChangeOrderError, "duplicate change item id #{item.id.inspect}"
          end
          ids << item.id
        end
      end
    end
  end
end
