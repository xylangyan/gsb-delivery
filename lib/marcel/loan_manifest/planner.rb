# frozen_string_literal: true

require "marcel/loan_manifest/card_types"

module Marcel
  module LoanManifest
    # A physical original awaiting a place on the delivery list. +io+ holds the
    # local attachment bytes; +declared_type+ is the archive's old operation
    # declaration, which the loan port must never trust.
    Item = Struct.new(:id, :display_name, :io, :declared_type, keyword_init: true)

    # One full path the volume side permits for an item, with its fee.
    Candidate = Struct.new(:item_id, :path, :cost, keyword_init: true) do
      def path_key
        path.downcase
      end
    end

    # A sign-off port. +source+ selects which real Marcel detection feeds it:
    # :declared runs the archive call (name + body + declared type), :name_only
    # runs the loan call (name + body only).
    Port = Struct.new(:name, :source, :required_type, :mode, keyword_init: true) do
      def accepts?(actual_type)
        case mode
        when :exact
          Marcel::Magic.canonical(actual_type) == Marcel::Magic.canonical(required_type)
        when :child
          Marcel::Magic.child?(actual_type, required_type)
        else
          raise ArgumentError, "unknown port mode #{mode.inspect}"
        end
      end
    end

    # The normalized types actually read at each detection source for one
    # candidate. These are Marcel's answers, never the input declaration.
    Receipt = Struct.new(:declared_call_type, :name_only_call_type, keyword_init: true)

    Assignment = Struct.new(:item, :candidate, :receipt, keyword_init: true)

    class Solution
      attr_reader :assignments, :total_cost

      def initialize(assignments)
        @assignments = assignments
        @total_cost = assignments.sum { |assignment| assignment.candidate.cost }
      end

      def found?
        true
      end
    end

    class Failure
      attr_reader :diagnostics

      def initialize(diagnostics)
        @diagnostics = diagnostics
      end

      def found?
        false
      end

      # Items with no candidate whose bytes can earn an acceptable label at
      # both ports, regardless of occupancy.
      def unlabellable_items
        diagnostics.select { |_, detail| detail[:passing].empty? }.keys
      end

      # Full paths that genuinely pass both ports but are already taken on the
      # target volume, keyed by item.
      def occupied_passable_paths
        diagnostics.to_h { |item_id, detail| [item_id, detail[:occupied_passing]] }
          .reject { |_, paths| paths.empty? }
      end
    end

    class Builder
      attr_reader :items, :candidates, :ports, :occupied_paths

      def initialize
        @items = {}
        @candidates = Hash.new { |hash, key| hash[key] = [] }
        @ports = []
        @occupied_paths = {}
      end

      def item(id, display_name:, io:, declared_type: nil)
        raise ArgumentError, "duplicate item #{id.inspect}" if @items.key?(id)

        @items[id] = Item.new(id: id, display_name: display_name, io: io, declared_type: declared_type)
      end

      # A path already occupied on the target volume. Stored under the volume
      # side's case-equivalent key.
      def occupy(path)
        @occupied_paths[path.downcase] = path
      end

      def allow(item_id, path, cost:)
        raise ArgumentError, "unknown item #{item_id.inspect}" unless @items.key?(item_id)

        @candidates[item_id] << Candidate.new(item_id: item_id, path: path, cost: cost)
      end

      def port(name, source:, requires:, mode: :exact)
        unless %i[declared name_only].include?(source)
          raise ArgumentError, "unknown detection source #{source.inspect}"
        end

        @ports << Port.new(name: name, source: source, required_type: requires, mode: mode)
      end

      def build
        raise "register at least one item" if @items.empty?
        raise "register at least one port" if @ports.empty?

        @items.each_key do |item_id|
          raise "no permitted paths registered for item #{item_id.inspect}" if @candidates[item_id].empty?
        end

        Planner.new(@items, @candidates, @ports, @occupied_paths)
      end
    end

    class Planner
      def initialize(items, candidates, ports, occupied_paths)
        @items = items
        @candidates = candidates
        @ports = ports
        @occupied_paths = occupied_paths
        @receipts = {}
        @verdicts = {}
      end

      def self.build(&block)
        builder = Builder.new
        block.call(builder)
        builder.build
      end

      def solve
        evaluate_all_candidates

        best = search
        return Solution.new(best) if best

        Failure.new(build_diagnostics)
      end

      private

      # Runs the two real Marcel detections for every permitted candidate and
      # records the normalized types each port actually reads.
      def evaluate_all_candidates
        @candidates.each do |item_id, candidates|
          item = @items.fetch(item_id)

          candidates.each do |candidate|
            declared_call_type = Marcel::MimeType.for(
              item.io, name: candidate.path, declared_type: item.declared_type
            )
            name_only_call_type = Marcel::MimeType.for(item.io, name: candidate.path)

            receipt = Receipt.new(
              declared_call_type: declared_call_type,
              name_only_call_type: name_only_call_type
            )
            @receipts[[item_id, candidate.path_key]] = receipt
            @verdicts[[item_id, candidate.path_key]] = verdict_for(receipt)
          end
        end
      end

      def receipt_for(item_id, candidate)
        @receipts.fetch([item_id, candidate.path_key])
      end

      def passable?(item_id, candidate)
        @verdicts.fetch([item_id, candidate.path_key]) == :pass
      end

      def verdict_for(receipt)
        @ports.all? do |port|
          actual_type =
            case port.source
            when :declared then receipt.declared_call_type
            when :name_only then receipt.name_only_call_type
            end

          port.accepts?(actual_type)
        end ? :pass : :reject
      end

      # Depth-first branch-and-bound in original-item and candidate registration
      # order, so the first minimum-cost completion is also the tie-break winner.
      def search
        item_ids = @items.keys
        occupied = @occupied_paths.keys.each_with_object({}) { |key, hash| hash[key] = true }
        best = { cost: nil, assignments: nil }

        visit = lambda do |index, taken_paths, assignments, spent|
          return if best[:cost] && spent >= best[:cost]

          if index == item_ids.size
            best[:cost] = spent
            best[:assignments] = assignments.dup
            return
          end

          item_id = item_ids[index]
          @candidates.fetch(item_id).each do |candidate|
            next if taken_paths.key?(candidate.path_key)
            next unless passable?(item_id, candidate)

            taken_paths[candidate.path_key] = true
            assignments << Assignment.new(
              item: @items.fetch(item_id),
              candidate: candidate,
              receipt: receipt_for(item_id, candidate)
            )
            visit.call(index + 1, taken_paths, assignments, spent + candidate.cost)
            assignments.pop
            taken_paths.delete(candidate.path_key)
          end
        end

        visit.call(0, occupied, [], 0)
        best[:assignments]
      end

      def build_diagnostics
        @items.to_h do |item_id, item|
          candidates = @candidates.fetch(item_id)
          passing, rejected = candidates.partition { |candidate| passable?(item_id, candidate) }

          occupied_passing = passing
            .select { |candidate| @occupied_paths.key?(candidate.path_key) }
            .map(&:path)

          rejected_details = rejected.map do |candidate|
            receipt = receipt_for(item_id, candidate)
            failures = @ports.reject do |port|
              actual_type = port.source == :declared ?
                receipt.declared_call_type : receipt.name_only_call_type
              port.accepts?(actual_type)
            end.map do |port|
              actual_type = port.source == :declared ?
                receipt.declared_call_type : receipt.name_only_call_type
              {
                port: port.name,
                required_type: Marcel::Magic.canonical(port.required_type),
                mode: port.mode,
                actual_type: actual_type
              }
            end

            { path: candidate.path, cost: candidate.cost, receipt: receipt, port_failures: failures }
          end

          [
            item_id,
            {
              item: item,
              passing: passing.map(&:path),
              occupied_passing: occupied_passing,
              rejected: rejected_details,
              contention: contention_for(item_id, passing)
            }
          ]
        end
      end

      # Passing paths this item shares with another item, so no two originals
      # could occupy them simultaneously even on an empty volume.
      def contention_for(item_id, passing)
        own_keys = passing.map(&:path_key)

        @candidates.each_with_object([]) do |(other_id, other_candidates), shared|
          next if other_id == item_id

          other_passable = other_candidates
            .select { |candidate| passable?(other_id, candidate) }
            .map(&:path_key)
          shared.concat((own_keys & other_passable).map { |key| passing.find { |candidate| candidate.path_key == key }.path })
        end.uniq
      end
    end
  end
end
