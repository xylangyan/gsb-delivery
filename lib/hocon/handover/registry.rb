# frozen_string_literal: true

require 'set'
require 'hocon/handover/errors'
require 'hocon/handover/sheet'

module Hocon
  module Handover
    # Holds the two reopenable editions of the collection config (the previous
    # edition and the currently effective edition) and answers every
    # cross-edition question the two shifts rely on.
    #
    # The name-based shift reopens by business stage name; the ordinal-based
    # shift reopens by the manifest ordinal it is holding. Because resigning a
    # release can move a stage to a different ordinal, the same ordinal may
    # open a *different* station in each edition: the registry makes that drift
    # explicit instead of silently picking one.
    class Registry
      PREVIOUS = :previous
      CURRENT = :current

      attr_reader :editions

      # @param previous [Sheet] the prior effective edition (上一版)
      # @param current [Sheet] the currently effective edition (当前生效版)
      def initialize(previous:, current:)
        @editions = { PREVIOUS => previous, CURRENT => current }
        @editions.each do |label, sheet|
          unless sheet.is_a?(Sheet)
            raise SheetError, "edition #{label.inspect} must be a Sheet"
          end
        end
      end

      def reopen(edition)
        @editions.fetch(edition)
      rescue KeyError
        raise SheetError, "unknown edition #{edition.inspect}"
      end

      def previous
        reopen(PREVIOUS)
      end

      def current
        reopen(CURRENT)
      end

      # Every declaration reachable by a business stage name, keyed by edition.
      # The name-based shift keeps working after a resign because the name is
      # looked up again in whichever edition it currently holds.
      def name_resolution(name)
        @editions.each_with_object({}) do |(label, sheet), out|
          out[label] = sheet.stage_by_name(name) if sheet.stage?(name)
        end
      end

      # Every declaration parked at a manifest ordinal, keyed by edition.
      def ordinal_resolution(ordinal)
        @editions.each_with_object({}) do |(label, sheet), out|
          stage = sheet.at_ordinal(ordinal)
          out[label] = stage unless stage.nil?
        end
      end

      # A stage can only be handed over when both editions still know the name
      # and both have a valid outgoing transition (or both declare terminal).
      def handover_safe?(name)
        decls = name_resolution(name)
        return false unless decls.key?(PREVIOUS) && decls.key?(CURRENT)

        decls.values.all? { |stage| valid_transition?(stage) }
      end

      # Ordinal drift: positions that open different stations across editions.
      # Each entry carries both declarations so the wrong-station hazard is
      # fully traceable to its two sources.
      def ordinal_drift
        shared_ordinals.filter_map do |ordinal|
          decls = ordinal_resolution(ordinal)
          names = decls.values.map(&:name).uniq
          next if names.size <= 1

          {
            ordinal: ordinal,
            declarations: decls.transform_values { |s| declaration(s) },
            stations: decls.transform_values(&:name)
          }
        end
      end

      # Source contention at one position: every declaration (across editions)
      # claiming that ordinal, with its individual source and declared target.
      # Two sources grabbing the same position are each separately queryable.
      def declarations_at(ordinal)
        ordinal_resolution(ordinal).transform_values { |s| declaration(s) }
      end

      # Snapshot of evidence used when a tender cannot produce a result usable
      # by both shifts. Everything here is traceable back to a reopened sheet.
      def evidence
        {
          ordinal_drift: ordinal_drift,
          source_contention: shared_ordinals.map do |ordinal|
            decls = ordinal_resolution(ordinal)
            {
              ordinal: ordinal,
              declarations: decls.transform_values { |s| declaration(s) }
            }
          end
        }
      end

      private

      def valid_transition?(stage)
        return true if stage.terminal?

        sheet = sheet_containing(stage)
        sheet.stage?(stage.target)
      end

      def sheet_containing(stage)
        @editions.each_value do |sheet|
          return sheet if sheet.stage?(stage.name)
        end
        raise SheetError, "dangling stage #{stage.name.inspect}"
      end

      def shared_ordinals
        @editions.values.flat_map(&:ordinals).uniq.sort
      end

      def declaration(stage)
        {
          name: stage.name,
          ordinal: stage.ordinal,
          source: stage.source,
          target: stage.terminal? ? TERMINAL : stage.target
        }
      end
    end
  end
end
