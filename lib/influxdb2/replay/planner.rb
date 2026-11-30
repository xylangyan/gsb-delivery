# frozen_string_literal: true

require 'set'
require_relative 'archive'
require_relative 'engine'

module InfluxDB2
  module Replay
    # Reconciliation row for one checkpoint query value.
    CheckpointReport = Struct.new(:checkpoint, :status, :actual, :supplier)

    # Reconciliation row for one signed per-line receipt.
    ReceiptReport = Struct.new(:receipt, :status, :accepted_fields, :rejected_fields)

    # Outcome of planning which archived batches the duty machine must replay.
    class Plan
      attr_reader :kept_batches, :dropped_batches, :total_bytes, :byte_budget,
                  :checkpoint_reports, :receipt_reports, :feasible, :affected, :simulation,
                  :infeasible_reason

      def initialize(kept_batches:, dropped_batches:, total_bytes:, byte_budget:,
                     checkpoint_reports:, receipt_reports:, feasible:, affected:, simulation:,
                     infeasible_reason: nil)
        @kept_batches = kept_batches
        @dropped_batches = dropped_batches
        @total_bytes = total_bytes
        @byte_budget = byte_budget
        @checkpoint_reports = checkpoint_reports
        @receipt_reports = receipt_reports
        @feasible = feasible
        @affected = affected
        @simulation = simulation
        @infeasible_reason = infeasible_reason
      end

      def within_budget?
        @byte_budget.nil? || @total_bytes <= @byte_budget
      end
    end

    # Selects the minimum-byte subset of whole batches (order untouched) that
    # preserves every checkpoint value and every signed receipt outcome.
    class Planner
      NODE_LIMIT = 2_000_000

      def initialize(archive)
        @archive = archive
        @resolver = ShardResolver.new(archive.shard_boundaries)
      end

      def plan
        mandatory = @archive.receipts.map(&:batch_id).uniq
        mandatory_batches = mandatory.map { |id| @archive.batch(id) }
        candidates = candidate_batches(mandatory)
        mandatory_set = mandatory_batches.map(&:id).to_set

        best = search(candidates, mandatory_set)
        if best[:feasible]
          chosen_ids = best[:ids]
          result = simulate(chosen_ids)
          budget_ok = within_budget?(best[:cost])
          build_plan(chosen_ids.to_set, result,
                     feasible: budget_ok,
                     affected: budget_ok ? [] :
                       affected_positions(candidates, result, mandatory_set, best[:cost]))
        else
          baseline = simulate(candidates.map(&:id))
          reason = best[:truncated] ? 'search reached its node limit before proving a solution' \
                                    : 'no subset of the batches reproduces every checkpoint and receipt'
          infeasible_plan(candidates, baseline, mandatory_set, reason: reason)
        end
      end

      private

      # Only batches carrying a (shard, field) referenced by a checkpoint or a
      # signed receipt can influence the facts; every other batch is droppable.
      def candidate_batches(mandatory)
        referenced = Set.new
        @archive.checkpoints.each do |checkpoint|
          referenced << shard_field(checkpoint.bucket, checkpoint.org, checkpoint.measurement,
                                    checkpoint.point_key.time_ns, checkpoint.field)
        end
        @archive.receipts.each do |receipt|
          line = find_line(receipt.batch_id, receipt.line_no)
          line.record[:fields].each_key do |field|
            referenced << shard_field(line.bucket, line.org, line.record[:measurement], line.time_ns, field)
          end
        end

        @archive.batches.select do |batch|
          next true if mandatory.include?(batch.id)

          batch.lines.any? do |line|
            line.record[:fields].any? do |field, _|
              referenced.include?(shard_field(line.bucket, line.org, line.record[:measurement],
                                              line.time_ns, field))
            end
          end
        end
      end

      def shard_field(bucket, org, measurement, time_ns, field)
        [bucket, org, measurement, @resolver.shard_id(bucket, org, time_ns), field]
      end

      def find_line(batch_id, line_no)
        batch = @archive.batch(batch_id)
        batch.lines.find { |line| line.line_no == line_no } ||
          raise(ArgumentError, "line #{line_no} not found in batch '#{batch_id}'")
      end

      # Depth-first branch and bound over keep/drop decisions. Receipt batches
      # are mandatory; branches already at or above the best feasible cost are
      # pruned. Keeping every candidate is not assumed feasible, because a
      # harmful type lock or overwrite can break a fact until its batch is
      # dropped.
      def search(candidates, mandatory_set)
        ordered = candidates.sort_by do |batch|
          mandatory_set.include?(batch.id) ? [0, 0] : [1, -batch.bytes]
        end
        best = { ids: nil, cost: Float::INFINITY, feasible: false, truncated: false }
        nodes = 0

        visit = lambda do |index, kept_ids, cost|
          nodes += 1
          if nodes > NODE_LIMIT
            best[:truncated] = true
            return
          end
          return if cost >= best[:cost]

          if index == ordered.length
            result = simulate(kept_ids)
            if result.feasible?
              best = { ids: kept_ids.dup, cost: cost, feasible: true }
            end
            return
          end

          batch = ordered[index]
          if mandatory_set.include?(batch.id)
            visit.call(index + 1, kept_ids + [batch.id], cost + batch.bytes)
            return
          end

          visit.call(index + 1, kept_ids + [batch.id], cost + batch.bytes)
          visit.call(index + 1, kept_ids, cost)
        end

        visit.call(0, [], 0)
        best
      end

      def within_budget?(cost)
        @archive.byte_budget.nil? || cost <= @archive.byte_budget
      end

      # Applies the given kept batches (in original archive order) to a fresh
      # engine and evaluates every fact against the resulting state.
      def simulate(kept_ids)
        kept_set = kept_ids.to_set
        engine = Engine.new(resolver: @resolver)
        line_results = {}
        @archive.batches.each do |batch|
          next unless kept_set.include?(batch.id)

          batch.lines.each do |line|
            line_results[[batch.id, line.line_no]] = engine.apply(line)
          end
        end
        Simulation.new(engine, line_results, @archive, kept_set)
      end

      def build_plan(chosen_set, result, feasible:, affected:, infeasible_reason: nil)
        kept = @archive.batches.select { |batch| chosen_set.include?(batch.id) }
        dropped = @archive.batches.reject { |batch| chosen_set.include?(batch.id) }
        Plan.new(
          kept_batches: kept,
          dropped_batches: dropped,
          total_bytes: kept.sum(&:bytes),
          byte_budget: @archive.byte_budget,
          checkpoint_reports: result.checkpoint_reports,
          receipt_reports: result.receipt_reports,
          feasible: feasible,
          affected: affected,
          simulation: result,
          infeasible_reason: infeasible_reason
        )
      end

      def infeasible_plan(candidates, baseline, mandatory_set, reason:)
        build_plan(candidates.map(&:id).to_set, baseline,
                   feasible: false,
                   affected: affected_positions(candidates, baseline, mandatory_set),
                   infeasible_reason: reason)
      end

      def affected_positions(candidates, result, mandatory_set, minimum_cost = nil)
        positions = []
        result.checkpoint_reports.reject { |report| report.status == :match }.each do |report|
          positions << { kind: 'checkpoint', label: report.checkpoint.label,
                         detail: "status=#{report.status} actual=#{report.actual.inspect}" }
        end
        result.receipt_reports.reject { |report| report.status == :satisfied }.each do |report|
          positions << { kind: 'receipt', label: report.receipt.label,
                         detail: "accepted=#{report.accepted_fields.inspect} " \
                                 "rejected=#{report.rejected_fields.inspect}" }
        end
        minimum_cost ||= candidates.select { |batch| mandatory_set.include?(batch.id) }.sum(&:bytes)
        if @archive.byte_budget && minimum_cost > @archive.byte_budget
          positions << { kind: 'budget', label: 'fact-preserving replay exceeds the byte budget',
                         detail: "minimum_required_bytes=#{minimum_cost} budget=#{@archive.byte_budget}" }
        end
        positions
      end

      # Full fact evaluation for one concrete kept-batch subset.
      class Simulation
        attr_reader :engine, :line_results

        def initialize(engine, line_results, archive, kept_set)
          @engine = engine
          @line_results = line_results
          @archive = archive
          @kept_set = kept_set
          @checkpoint_reports = evaluate_checkpoints
          @receipt_reports = evaluate_receipts
        end

        attr_reader :checkpoint_reports, :receipt_reports

        def feasible?
          @checkpoint_reports.all? { |report| report.status == :match } &&
            @receipt_reports.all? { |report| report.status == :satisfied }
        end

        private

        def evaluate_checkpoints
          @archive.checkpoints.map do |checkpoint|
            stored = @engine.point_value(checkpoint.bucket, checkpoint.org, checkpoint.measurement,
                                         checkpoint.point_key, checkpoint.field)
            if stored.nil?
              CheckpointReport.new(checkpoint, :missing, nil, nil)
            elsif checkpoint.matches?(stored)
              CheckpointReport.new(checkpoint, :match, stored,
                                   "#{stored[:batch_id]}:#{stored[:line_no]}")
            else
              CheckpointReport.new(checkpoint, :mismatch, stored,
                                   "#{stored[:batch_id]}:#{stored[:line_no]}")
            end
          end
        end

        def evaluate_receipts
          @archive.receipts.map do |receipt|
            result = @line_results[[receipt.batch_id, receipt.line_no]]
            if result.nil?
              ReceiptReport.new(receipt, :batch_dropped, [], [])
            elsif receipt.satisfied_by?(result)
              ReceiptReport.new(receipt, :satisfied, result.accepted_fields, result.rejected_fields)
            else
              ReceiptReport.new(receipt, :unsatisfied, result.accepted_fields, result.rejected_fields)
            end
          end
        end
      end
    end
  end
end
