# frozen_string_literal: true

require_relative "symbolic_evaluator"

class CSV
  class Catalog
    # Answers queries over a half-open logical-line window without flattening
    # run-length templates.
    class Query
      Result = Struct.new(:line, :index, :header, :quoted, :original,
                          :value, :steps, keyword_init: true) do
        def info
          CSV::FieldInfo.new(index, line, header, quoted)
        end

        def to_h
          {
            line: line,
            index: index,
            header: header,
            quoted: quoted,
            original: original,
            value: value,
            steps: steps,
          }
        end
      end

      Group = Struct.new(:value, :count, :lines, keyword_init: true) do
        def size
          count
        end

        def first_lineno
          @first_lineno
        end

        attr_writer :first_lineno
      end

      attr_reader :table, :evaluator

      def initialize(table, evaluator = nil)
        @table = table
        @evaluator = evaluator || SymbolicEvaluator.new(table)
      end

      # Returns a Hash of value (or value class) => count.
      def count(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                by_value: false, &matcher)
        groups = group(level, index: index,
                             start_lineno: start_lineno,
                             stop_lineno: stop_lineno,
                             by_value: by_value,
                             &matcher)
        groups.to_h {|group| [group.value, group.count] }
      end
      alias_method :tally, :count

      # Returns Groups ordered by first occurrence in the window.
      def group(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                by_value: false, &matcher)
        start_lineno, stop_lineno = window(start_lineno, stop_lineno)
        groups = []
        each_residue(index) do |template, idx, residue|
          template_start = [start_lineno, template.first_lineno].max
          template_stop = [stop_lineno, template.last_lineno + 1].min
          next if template_stop <= template_start
          allowed = residue.lines
          allowed = allowed.intersect(line_congruence(level)) if line_congruence(level)
          next if allowed.empty?
          if matcher
            allowed = filter_residue(allowed, template, idx, template_start,
                                     template_stop, &matcher)
            next if allowed.empty?
          end
          count = allowed.count_in(template_start, template_stop)
          next if count <= 0
          key = by_value ? residue.value : residue.value.class
          group = groups.find {|candidate| candidate.value == key }
          if group
            group.count += count
            group.lines = group.lines.union(allowed)
            first = allowed.first_at_or_after(template_start, template_stop)
            if first and group.first_lineno and group.first_lineno > first
              group.first_lineno = first
            end
          else
            group = Group.new(value: key, count: count, lines: allowed)
            group.first_lineno = allowed.first_at_or_after(template_start,
                                                           template_stop)
            groups << group
          end
        end
        groups.sort_by do |group|
          [group.first_lineno || Float::INFINITY, group.value.to_s]
        end
      end

      # Returns the first matching Result, or nil.
      def find(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
               &matcher)
        find_all(level, index: index,
                        start_lineno: start_lineno,
                        stop_lineno: stop_lineno,
                        limit: 1, &matcher).first
      end

      def find_all(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                   limit: nil, &matcher)
        start_lineno, stop_lineno = window(start_lineno, stop_lineno)
        results = []
        each_residue(index) do |template, idx, residue|
          template_start = [start_lineno, template.first_lineno].max
          template_stop = [stop_lineno, template.last_lineno + 1].min
          next if template_stop <= template_start
          allowed = residue.lines
          if line_congruence(level)
            allowed = allowed.intersect(line_congruence(level))
          end
          next if allowed.empty?
          if matcher
            allowed = filter_residue(allowed, template, idx, template_start,
                                     template_stop, &matcher)
            next if allowed.empty?
          end
          allowed.each(template_start, template_stop) do |lineno|
            results << result_for(template, idx, lineno)
          end
        end
        results.sort_by!(&:line)
        results = results.first(limit) if limit
        results
      end

      # Describes the provenance of one line's field(s), including every
      # step that actually received the field.
      def inspect_line(lineno, index = nil)
        template = table.version.template_at(lineno)
        return nil if template.nil?
        record = table.record_at(lineno)
        indexes = index.nil? ? record.fields.each_index.to_a : [index]
        indexes.map do |idx|
          trace = evaluator.trace_at(template, idx, lineno)
          Result.new(
            line: lineno,
            index: idx,
            header: table.header_for(idx),
            quoted: record.quoted?(idx),
            original: record.fields[idx],
            value: trace[:value],
            steps: trace[:steps]
          )
        end
      end
      alias_method :at, :inspect_line

      private

      def window(start_lineno, stop_lineno)
        start_lineno ||=
          table.version.first_lineno || table.version.data_start_lineno
        stop_lineno ||= (table.version.last_lineno || (start_lineno - 1)) + 1
        [start_lineno, stop_lineno]
      end

      def line_congruence(level)
        case level
        when Congruence
          level
        when Hash
          level[:line]
        when Array
          level[0] if level[0].is_a?(Congruence)
        end
      end

      def filter_residue(lines, template, index, start_lineno, stop_lineno,
                         &matcher)
        first = lines.first_at_or_after(start_lineno, stop_lineno)
        return CongruenceSet::EMPTY if first.nil?
        result = result_for(template, index, first)
        if matcher.arity == 1
          matcher.call(result)
        else
          matcher.call(result, lines)
        end ? lines : CongruenceSet::EMPTY
      end

      def each_residue(index)
        table.version.templates.each do |template|
          columns = index.nil? ? template.record.fields.each_index.to_a : [index]
          columns.each do |idx|
            evaluator.residues(template)[idx].each do |residue|
              yield template, idx, residue
            end
          end
        end
      end

      def result_for(template, index, lineno)
        trace = evaluator.trace_at(template, index, lineno)
        record = template.record.with_lineno(lineno)
        Result.new(
          line: lineno,
          index: index,
          header: table.header_for(index),
          quoted: record.quoted?(index),
          original: record.fields[index],
          value: trace[:value],
          steps: trace[:steps]
        )
      end
    end
  end
end
