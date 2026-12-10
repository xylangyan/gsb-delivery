# frozen_string_literal: true

require 'set'
require 'hocon/handover/errors'

module Hocon
  module Handover
    # A single business stage (a "station" / 站点) declared on a handover
    # sheet. Each declaration states:
    #
    #   name    - the business stage name the name-based shift keys on
    #   ordinal - the one-based sequence number the ordinal-based shift keys on
    #   source  - where this station's shared collection config comes from
    #   target  - what the config declares must happen after this stage:
    #             another stage name, or a terminal symbol such as :terminal
    Stage = Struct.new(:name, :ordinal, :source, :target, keyword_init: true) do
      def terminal?
        target == TERMINAL
      end
    end

    # Sentinel target meaning "the run ends here" (终点).
    TERMINAL = :terminal

    # A handover sheet is one effective edition of the collection config
    # (上一版 / 当前生效版). It is an immutable, validated index over a list of
    # Stage declarations and can be reopened by either shift.
    class Sheet
      attr_reader :edition, :stages

      # @param edition [String, Symbol] edition label (e.g. "previous", "current")
      # @param stages [Array<Hash, Stage>] raw stage declarations
      def initialize(edition, stages)
        @edition = edition
        @stages = stages.map { |s| coerce(s) }
        validate!
        @by_name = {}
        @by_ordinal = {}
        @stages.each do |stage|
          @by_name[stage.name] = stage
          @by_ordinal[stage.ordinal] = stage
        end
      end

      # --- lookups required by the two shifts -----------------------------

      def stage_by_name(name)
        @by_name.fetch(name)
      rescue KeyError
        raise SheetError, "#{edition_label}: unknown business stage name #{name.inspect}"
      end

      def stage_by_ordinal(ordinal)
        @by_ordinal.fetch(normalize_ordinal(ordinal))
      rescue KeyError
        raise SheetError,
              "#{edition_label}: no stage carrying ordinal #{ordinal.inspect}"
      end

      def stage?(name)
        @by_name.key?(name)
      end

      # Resolve whatever key a shift is holding (a name or an ordinal) to the
      # concrete stage this edition opens at that position.
      def resolve(handle)
        case handle
        when Integer then stage_by_ordinal(handle)
        else stage_by_name(handle)
        end
      end

      # Follow this edition's declared transitions from a starting stage.
      # Returns the ordered list of visited stages, stopping at the terminal.
      # A block, when given, is called with each visited stage and may abort
      # the walk via :stop.
      def trace(start_name)
        stage = stage_by_name(start_name)
        visited = []
        seen = Set.new
        loop do
          if seen.include?(stage.name)
            raise DispatchError.new(
              "#{edition_label}: transition loops back at stage " \
              "#{stage.name.inspect} (#{visited_names(visited)})",
              visited
            )
          end
          seen << stage.name
          visited << stage
          break if stage.terminal?

          stage = stage_by_name(stage.target)
        end
        visited
      end

      # --- cross-sheet reconciliation helpers -----------------------------

      def ordinals
        @by_ordinal.keys
      end

      # Declaration(s) parked at a given ordinal. Two sources grabbing the same
      # position are each individually queryable through the registry; on a
      # single sheet an ordinal is unique, so this returns one Stage.
      def at_ordinal(ordinal)
        @by_ordinal[normalize_ordinal(ordinal)]
      end

      def source_of(name)
        stage_by_name(name).source
      end

      protected

      def edition_label
        "sheet #{edition.inspect}"
      end

      private

      def coerce(raw)
        return raw if raw.is_a?(Stage)

        Stage.new(
          name: raw[:name] || raw['name'],
          ordinal: normalize_ordinal(raw[:ordinal] || raw['ordinal']),
          source: raw[:source] || raw['source'],
          target: (raw[:target] || raw['target'] || TERMINAL)
        )      end

      def normalize_ordinal(value)
        Integer(value)
      rescue ArgumentError, TypeError
        raise SheetError, "#{edition_label}: ordinal #{value.inspect} is not an integer"
      end

      def validate!
        if @stages.empty?
          raise SheetError, "#{edition_label}: declares no stages"
        end

        seen_names = {}
        seen_ordinals = {}
        @stages.each do |stage|
          unless stage.name.is_a?(String) && !stage.name.empty?
            raise SheetError, "#{edition_label}: every stage needs a non-empty name"
          end
          if seen_names.key?(stage.name)
            raise SheetError,
                  "#{edition_label}: duplicate stage name #{stage.name.inspect}"
          end
          seen_names[stage.name] = true

          if stage.ordinal <= 0
            raise SheetError,
                  "#{edition_label}: ordinal for #{stage.name.inspect} must be one-based"
          end
          if seen_ordinals.key?(stage.ordinal)
            raise SheetError,
                  "#{edition_label}: ordinal #{stage.ordinal} claimed by both " \
                  "#{seen_ordinals[stage.ordinal].inspect} and #{stage.name.inspect}"
          end
          seen_ordinals[stage.ordinal] = stage.name

          unless stage.source.is_a?(String) && !stage.source.empty?
            raise SheetError,
                  "#{edition_label}: stage #{stage.name.inspect} needs a config source"
          end
        end

        @stages.each do |stage|
          next if stage.terminal?
          unless stage.target.is_a?(String) && seen_names.key?(stage.target)
            raise SheetError,
                  "#{edition_label}: stage #{stage.name.inspect} targets unknown " \
                  "#{stage.target.inspect} (known: #{seen_names.keys.sort.inspect})"
          end
        end
      end

      def visited_names(visited)
        visited.map(&:name).inspect
      end
    end
  end
end
