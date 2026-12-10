# frozen_string_literal: true

require 'set'
require 'hocon/handover/errors'
require 'hocon/handover/sheet'

module Hocon
  module Handover
    # One recorded step in a reproducible handover history.
    HandoverStep = Struct.new(:edition, :handle, :stage, :ordinal, :source,
                              :target, :via, keyword_init: true)

    # A Release is the concrete collection config that gets reopened after a
    # change order is applied to one edition. Both shifts reopen the *same*
    # Release; they merely enter it through different handles (name vs.
    # ordinal). Every adopted change item is applied at most once and its fee
    # is counted exactly once.
    class Release
      attr_reader :base_edition, :adopted, :fee

      # @param registry [Registry]
      # @param base_edition [Symbol] Registry::PREVIOUS or CURRENT
      # @param order [ChangeOrder]
      # @param adoptions [Hash] item_id => chosen value (each id at most once)
      def initialize(registry, base_edition, order, adoptions = {})
        @registry = registry
        @base_edition = base_edition
        @order = order
        @adopted = {}
        adoptions.each { |id, value| adopt!(id, value) }
        @fee = @adopted.sum { |id, _| @order[id].fee }
        @effective = build_effective_sheet
      end

      def release_id
        return base_edition.to_s if @adopted.empty?

        "#{base_edition}:#{@adopted.keys.join('+')}"
      end

      # Reopen this finished result the way the name-based shift does.
      def reopen_by_name(name)
        @effective.stage_by_name(name)
      end

      # Reopen this finished result the way the ordinal-based shift does.
      def reopen_by_ordinal(ordinal)
        @effective.stage_by_ordinal(ordinal)
      end

      def stage?(name)
        @effective.stage?(name)
      end

      # Reproducible history from a sign-off start. +handle+ describes how the
      # receiving shift enters this release (a stage name or a manifest
      # ordinal). The walk follows the effective transitions to the terminal,
      # recording every station actually signed off.
      def trace(handle)
        start = @effective.resolve(handle)
        stages = @effective.trace(start.name)
        stages.map do |stage|
          HandoverStep.new(
            edition: base_edition,
            handle: handle,
            stage: stage.name,
            ordinal: stage.ordinal,
            source: stage.source,
            target: stage.terminal? ? TERMINAL : stage.target,
            via: transition_via(stage.name)
          )
        end
      end

      def effective_declarations
        @effective.stages.map do |stage|
          {
            name: stage.name,
            ordinal: stage.ordinal,
            source: stage.source,
            target: stage.terminal? ? TERMINAL : stage.target
          }
        end
      end

      private

      def adopt!(id, value)
        item = @order[id]
        if @adopted.key?(id)
          raise ChangeOrderError, "change item #{id.inspect} may be adopted only once"
        end
        unless item.allowed.include?(value)
          raise ChangeOrderError,
                "change item #{id.inspect}: value #{value.inspect} not in allowed " \
                "#{item.allowed.inspect}"
        end
        @adopted[id] = value
      end

      def transition_via(stage_name)
        @adopted.each do |id, value|
          item = @order[id]
          return id if item.kind == :transition && item.ref == stage_name &&
                       normalize_target(value) != @registry.reopen(base_edition)
                                                        .stage_by_name(stage_name).target
        end
        nil
      end

      def build_effective_sheet
        base = @registry.reopen(base_edition)
        overrides = {}
        ordinal_map = {}

        @adopted.each do |id, value|
          item = @order[id]
          case item.kind
          when :transition
            target = normalize_target(value)
            unless target == TERMINAL || base.stage?(target)
              raise ChangeOrderError,
                    "change item #{id.inspect}: transition target #{target.inspect} " \
                    "is not a known stage or the terminal"
            end
            overrides[item.ref] = target
          when :ordinal
            ordinal_map[item.ref] = Integer(value)
          end
        end

        stages = base.stages.map do |stage|
          Stage.new(
            name: stage.name,
            ordinal: ordinal_map.fetch(stage.name, stage.ordinal),
            source: stage.source,
            target: overrides.fetch(stage.name, stage.target)
          )
        end

        Sheet.new(base_edition, stages)
      rescue SheetError => e
        # Re-raise ordinal contention / dangling targets as a traceable
        # change-order failure carrying the adopted items.
        raise ChangeOrderError,
              "cannot reopen release from edition #{base_edition.inspect} with " \
              "adoptions #{@adopted.keys.inspect}: #{e.message}"
      end

      def normalize_target(value)
        value == TERMINAL || value.to_s == 'terminal' ? TERMINAL : value
      end
    end
  end
end
