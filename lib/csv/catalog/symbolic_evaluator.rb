# frozen_string_literal: true

require_relative "condition"
require_relative "step"
require_relative "congruence_set"

class CSV
  class Catalog
    # A symbolic result: a line-number set associated with one reachable
    # value.  +blocked+ is true when the value is not a String and therefore
    # cannot enter a later step.
    class Residue
      attr_reader :lines, :value, :trace, :blocked

      def initialize(lines, value, trace = nil, blocked: false)
        @lines = lines
        @value = value
        @trace = trace
        @blocked = blocked
        freeze
      end

      def blocked?
        blocked
      end

      def count_in(start_lineno, stop_lineno)
        lines.count_in(start_lineno, stop_lineno)
      end

      def ==(other)
        other.is_a?(self.class) and
          lines == other.lines and value == other.value and
          blocked == other.blocked and trace == other.trace
      end
    end

    # Evaluates a pipeline symbolically over a Template.
    #
    # For each column, static field data split the run into a small set of
    # residues keyed by the current value.  Line congruences are intersected
    # exactly, so a template with a billion records is never walked line by
    # line, and no common period is ever materialized.
    class SymbolicEvaluator
      attr_reader :table, :pipeline

      def initialize(table, pipeline = table.pipeline)
        @table = table
        @pipeline = pipeline
      end

      # Returns an Array (by column) of Arrays of Residue objects.
      def residues(template)
        record = template.record
        record.fields.each_index.map do |index|
          residues_for_column(template, index)
        end
      end

      # The value for one concrete line of a template.
      def value_at(template, index, lineno)
        record = template.record
        info = table.info_for(record.with_lineno(lineno), index)
        pipeline.call(record.fields[index], info, record.fields[index], nil)
      end

      # Detailed per-step trace for one concrete field.
      def trace_at(template, index, lineno)
        record = template.record
        info = table.info_for(record.with_lineno(lineno), index)
        trace = []
        value = pipeline.call(record.fields[index], info, record.fields[index], trace)
        {
          index: index,
          line: lineno,
          header: info.header,
          quoted: info.quoted?,
          original: record.fields[index],
          value: value,
          steps: trace,
        }
      end

      private

      def residues_for_column(template, index)
        field = template.record.fields[index]
        # An initial nil does enter the first step; accept_nil only skips
        # steps after a nil has been produced.
        should_skip = field.nil? && pipeline.accept_nil

        partitions = [{
          lines: whole,
          value: field,
          blocked: false,
          trace: [],
          done: should_skip,
        }]

        unless should_skip
          pipeline.steps.each_with_index do |step, step_index|
            break if partitions.empty?
            partitions = apply_step(partitions, step, step_index, template, index)
            partitions = coalesce(partitions)
          end
        end

        partitions.map do |partition|
          Residue.new(partition[:lines], partition[:value],
                      partition[:trace].freeze, blocked: partition[:blocked])
        end
      end

      def apply_step(partitions, step, step_index, template, index)
        info = table.info_for(template.record.with_lineno(template.first_lineno), index)
        next_partitions = []

        partitions.each do |partition|
          if partition[:done]
            next_partitions << partition
            next
          end

          if partition[:blocked]
            next_partitions << partition.merge(done: true)
            next
          end

          matching, not_matching = split(partition[:lines], step, info,
                                         partition[:value],
                                         template.record.fields[index])
          if matching.empty?
            next_partitions << partition
            next
          end

          original_field = template.record.fields[index]
          produced = step.output.call(partition[:value], original_field)
          blocked = !produced.is_a?(String)
          trace = partition[:trace] + [{
            step: step_index,
            received: partition[:value],
            matched: true,
            produced: produced,
            halted_after: blocked,
          }]
          next_partitions << {
            lines: matching,
            value: produced,
            blocked: blocked,
            trace: trace,
            done: blocked,
          }
          unless not_matching.empty?
            next_partitions << {
              lines: not_matching,
              value: partition[:value],
              blocked: false,
              trace: partition[:trace] + [{
                step: step_index,
                received: partition[:value],
                matched: false,
                produced: partition[:value],
                halted_after: false,
              }],
              done: false,
            }
          end
        end
        next_partitions
      end

      def split(lines, step, info, value, original_field)
        condition = step.condition
        unless condition.static_match?(info, value, original_field)
          return [CongruenceSet::EMPTY, lines]
        end
        return [lines, CongruenceSet::EMPTY] if condition.line.nil?
        [lines.intersect(condition.line), lines.subtract(condition.line)]
      end

      def coalesce(partitions)
        merged = []
        partitions.each do |partition|
          existing = merged.find do |candidate|
            candidate[:lines] == partition[:lines] and
              candidate[:value] == partition[:value] and
              candidate[:blocked] == partition[:blocked] and
              candidate[:trace] == partition[:trace] and
              candidate[:done] == partition[:done]
          end
          if existing
            existing[:lines] = existing[:lines].union(partition[:lines])
          else
            merged << partition
          end
        end
        merged
      end

      def whole
        CongruenceSet.new(Congruence.new(1, 0))
      end
    end
  end
end
