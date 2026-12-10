# frozen_string_literal: true

require 'set'
require 'hocon/handover/errors'
require 'hocon/handover/registry'
require 'hocon/handover/release'

module Hocon
  module Handover
    # What a signed dispatch must satisfy.
    #
    # start     - the sign-off stage (签认起点), entered by name
    # required  - stage names that must be signed off along the way, in order
    # terminal  - the required end point (终点); defaults to TERMINAL
    DispatchRequest = Struct.new(:start, :required, :terminal, keyword_init: true) do
      def initialize(start:, required: [], terminal: TERMINAL)
        super
      end
    end

    class Engine
      def initialize(registry, order)
        @registry = registry
        @order = order
      end

      # Walk the two live editions, allowing a handoff switch to the previous
      # or current edition before every transition. At a stage the receiver may
      # continue on whichever edition currently held offers a valid transition
      # there. This is a backtracking search over those choices, so it finds a
      # delivery whenever any legal sequence of handoffs exists.
      #
      # Returns a reproducible history; raises DispatchError (with the deepest
      # partial history reached) on a wrong station, loop, missing sign-off or
      # a wrong terminal.
      def feasible_walk(request)
        found, dead_end = search(request, request.start, [], Set.new)
        return found if found

        reason = dead_end[:reason]
        raise DispatchError.new(
          "#{reason}; start=#{request.start.inspect}, " \
          "required=#{Array(request.required).inspect}",
          dead_end[:history]
        )
      end

      # Reopen the same finished result through both shifts and confirm both
      # reach the required terminal through the required stations.
      def deliverable?(release, request)
        name_history = begin
          release.trace(request.start)
        rescue HandoverError
          nil
        end
        return false if name_history.nil?

        start_stage = release.reopen_by_name(request.start)
        ordinal_history = begin
          release.trace(start_stage.ordinal)
        rescue HandoverError
          nil
        end
        return false if ordinal_history.nil?

        same_route?(name_history, ordinal_history) &&
          covers?(name_history, request) &&
          covers?(ordinal_history, request)
      end

      # Enumerate every legal adoption set, build the resulting release on each
      # viable base edition, keep releases both shifts can reopen into a correct
      # delivery, and return the cheapest. When nothing is usable by both
      # shifts, raise TenderConflict carrying traceable evidence while retaining
      # the previously issued edition.
      def tender(request)
        candidates = []
        conflicts = []

        each_adoption_set do |adoptions, edition|
          release = begin
            Release.new(@registry, edition, @order, adoptions)
          rescue HandoverError => e
            conflicts << conflict_record(edition, adoptions, e)
            next
          end

          if deliverable?(release, request)
            candidates << release
          else
            conflicts << conflict_record(edition, adoptions,
                                         undeliverable_reason(release, request))
          end
        end

        if candidates.empty?
          raise TenderConflict.new(
            "no finished result is reopenable by both shifts",
            conflicts: conflicts,
            retained_version: Registry::PREVIOUS
          )
        end

        candidates.min_by { |release| [release.fee, release.release_id] }
      end

      private

      # Depth-first search over the edition available at each stage. A stage
      # may be entered through whichever edition the receiver currently holds;
      # the search tries every legal edition so any achievable sequence of
      # handoffs is found. Returns [history, nil] on success, otherwise
      # [nil, dead_end] where dead_end carries the deepest path and its reason.
      def search(request, current_name, history, seen)
        if seen.include?(current_name)
          return [nil, dead_end(history,
                                "transition loops back at #{current_name.inspect}")]
        end

        choices = edition_choices(current_name)
        if choices.empty?
          return [nil, dead_end(history,
                                "no held edition offers a valid transition at " \
                                "#{current_name.inspect}")]
        end

        deepest = dead_end(history, "no delivery from #{current_name.inspect}")
        choices.each do |edition, stage|
          step = HandoverStep.new(
            edition: edition,
            handle: current_name,
            stage: stage.name,
            ordinal: stage.ordinal,
            source: stage.source,
            target: stage.terminal? ? TERMINAL : stage.target,
            via: nil
          )
          next_history = history + [step]

          if stage.terminal?
            if covers?(next_history, request)
              return [next_history, nil]
            end
            deepest = deeper(deepest,
                             dead_end(next_history, 'reached terminal but a ' \
                                                    'required sign-off is missing'))
            next
          end

          found, dead_end = search(request, stage.target, next_history,
                                   seen + [current_name])
          return [found, nil] if found

          deepest = deeper(deepest, dead_end)
        end

        [nil, deepest]
      end

      def edition_choices(stage_name)
        @registry.editions.filter_map do |label, sheet|
          next unless sheet.stage?(stage_name)

          stage = sheet.stage_by_name(stage_name)
          [label, stage] if stage.terminal? || sheet.stage?(stage.target)
        end
      end

      def dead_end(history, reason)
        { history: history, reason: reason }
      end

      def deeper(left, right)
        right[:history].size > left[:history].size ? right : left
      end

      def same_route?(left, right)
        left.map(&:stage) == right.map(&:stage)
      end

      def covers?(history, request)
        names = history.map(&:stage)
        return false unless names.first == request.start

        required = Array(request.required)
        visited_required = names.select { |name| required.include?(name) }
        return false unless visited_required == required

        last = history.last
        if request.terminal == TERMINAL
          last.target == TERMINAL
        else
          last.stage == request.terminal
        end
      end

      def undeliverable_reason(release, request)
        name_history = begin
          release.trace(request.start)
        rescue HandoverError => e
          return e
        end

        unless covers?(name_history, request)
          return RuntimeError.new(
            "name shift route for #{request.start.inspect} misses required " \
            "stations or reaches the wrong terminal"
          )
        end

        start_stage = release.reopen_by_name(request.start)
        ordinal_history = begin
          release.trace(start_stage.ordinal)
        rescue HandoverError => e
          return e
        end

        if name_history.map(&:stage) != ordinal_history.map(&:stage)
          RuntimeError.new(
            "ordinal shift holding ordinal #{start_stage.ordinal} reopens a " \
            "different route (#{ordinal_history.map(&:stage).inspect}) than the " \
            "name shift (#{name_history.map(&:stage).inspect})"
          )
        else
          RuntimeError.new("release is not deliverable for #{request.start.inspect}")
        end
      end

      def each_adoption_set
        ids = @order.items.map(&:id)
        editions = [Registry::PREVIOUS, Registry::CURRENT]
        # Every subset (each item adopted at most once), including the empty set.
        subsets = (0..ids.size).flat_map do |size|
          ids.combination(size).to_a
        end
        subsets.each do |chosen|
          value_combinations(chosen).each do |adoptions|
            editions.each { |edition| yield(adoptions, edition) }
          end
        end
      end

      def value_combinations(chosen_ids)
        return [{}] if chosen_ids.empty?

        options = chosen_ids.map do |id|
          @order[id].allowed.map { |value| [id, value] }
        end
        head, *rest = options
        head.product(*rest).map { |pairs| Hash[pairs] }
      end

      def conflict_record(edition, adoptions, error)
        {
          edition: edition,
          adopted: adoptions.dup,
          reason: error.message,
          evidence: @registry.evidence
        }
      end
    end
  end
end
