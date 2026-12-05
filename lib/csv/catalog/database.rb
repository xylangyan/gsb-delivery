# frozen_string_literal: true

require_relative "reader"
require_relative "repository"
require_relative "table"
require_relative "query"

class CSV
  class Catalog
    # A versioned CSV classification table.
    #
    # A catalog is opened from CSV, keeps every revision as an immutable
    # run-length snapshot, and lets a query run against a chosen revision.
    class Database
      attr_reader :pipeline, :columns

      def initialize(source = nil, pipeline: nil, columns: nil, **options)
        @pipeline = normalize_pipeline(pipeline || Pipeline.new)
        @columns = columns
        @versions = {}
        @repository = Repository.new(self)
        if source
          @versions[1] = read_version(source, 1, **options)
        end
      end

      def versions
        @versions.keys.sort
      end

      def version(number = nil)
        number ||= versions.last
        @versions.fetch(number) do
          raise ArgumentError, "unknown version: #{number.inspect}"
        end
      end

      def latest
        version(versions.last)
      end

      def table(number = nil)
        Table.new(self, version(number), pipeline, columns)
      end
      alias_method :open, :table

      def commit(records_or_templates, header: nil, parent: nil, number: nil,
                 data_start_lineno: nil)
        parent_version = parent && version(parent)
        header ||= parent_version && parent_version.header
        data_start_lineno ||=
          if parent_version
            parent_version.data_start_lineno
          else
            header ? 2 : 1
          end
        number ||= (versions.last || 0) + 1
        if @versions.key?(number)
          raise ArgumentError, "version already exists: #{number}"
        end
        version = @repository.version(
          records_or_templates,
          header: header,
          number: number,
          data_start_lineno: data_start_lineno
        )
        @versions[number] = version
        number
      end

      # Appends complete records at the end of the chosen version.
      def append(records, into: nil, number: nil)
        source = version(into)
        records = complete_records(records, source)
        header = source.header
        data_start = source.data_start_lineno
        templates = source.templates.dup
        lineno = source.last_lineno ? source.last_lineno + 1 : data_start
        records.each do |record|
          templates << Template.new(record.with_lineno(lineno), lineno, 1)
          lineno += 1
        end
        commit(templates, header: header, parent: source.number,
               number: number, data_start_lineno: data_start)
      end

      # Inserts complete records immediately before logical line +lineno+.
      #
      # Lines after the insertion point shift right.  The header is not a
      # data record and keeps its own line number.
      def insert(lineno, records, into: nil, number: nil)
        source = version(into)
        records = complete_records(records, source)
        assert_line_in_window!(lineno, source)
        header = source.header
        data_start = source.data_start_lineno
        before, after = source.split_at(lineno)
        shifted_after = after.map {|template| template.shifted(records.size) }
        inserted = []
        current = lineno
        records.each do |record|
          inserted << Template.new(record.with_lineno(current), current, 1)
          current += 1
        end
        commit(before + inserted + shifted_after,
               header: header,
               parent: source.number,
               number: number,
               data_start_lineno: data_start)
      end

      # Removes the records at the given logical lines.  Only whole records
      # may be removed.  Later lines shift left.
      #
      # +lines+ may be an Integer, an Array of Integers, a Range or a
      # Congruence.  Runs are split around removed lines, so even a template
      # holding hundreds of millions of records is not walked linearly.
      def delete(lines, from: nil, number: nil)
        source = version(from)
        selection = LineSelection.new(lines, source)
        raise ArgumentError, "no lines given" if selection.empty?

        kept = []
        source.templates.each do |template|
          remove_at(template, selection).each do |slice|
            kept << slice
          end
        end

        if kept.sum(&:count) == source.size
          raise ArgumentError, "no record at the given lines"
        end

        commit(kept, header: source.header, parent: source.number,
               number: number, data_start_lineno: source.data_start_lineno)
      end

      # Removes records in a half-open pair of business line numbers.
      def retract(start_lineno, stop_lineno, from: nil, number: nil)
        delete([start_lineno, stop_lineno - 1], from: from, number: number)
      end

      # Returns a new catalog whose latest snapshot is +version+.
      def branch(number = nil)
        copy = self.class.new(pipeline: pipeline, columns: columns)
        source = version(number)
        copy.commit(source.templates,
                    header: source.header,
                    data_start_lineno: source.data_start_lineno)
        copy
      end

      # Serializes every version to a simple Ruby data structure.
      def snapshot
        {
          pipeline: pipeline.steps.map(&:to_h),
          columns: columns,
          versions: versions.to_h do |number|
            version = version(number)
            [number, {
              header: version.header && {
                fields: version.header.fields,
                quoted: version.header.quoted,
                lineno: version.header.lineno,
              },
              data_start_lineno: version.data_start_lineno,
              templates: version.templates.map do |template|
                {
                  fields: template.record.fields,
                  quoted: template.record.quoted,
                  first_lineno: template.first_lineno,
                  count: template.count,
                }
              end,
            }]
          end,
        }
      end

      def reload
        self
      end

      # Reopens a catalog from Database#snapshot.
      def self.from_snapshot(snapshot)
        pipeline = Pipeline.new(snapshot[:pipeline] || [])
        catalog = new(pipeline: pipeline, columns: snapshot[:columns])
        snapshot[:versions].each do |number, version|
          number = Integer(number)
          header_data = version[:header]
          header = header_data && Record.new(
            header_data[:fields],
            header_data[:quoted],
            header_data[:lineno]
          )
          templates = version[:templates].map do |template|
            record = Record.new(template[:fields], template[:quoted])
            Template.new(record, template[:first_lineno], template[:count])
          end
          catalog.commit(templates,
                         header: header,
                         number: number,
                         data_start_lineno: version[:data_start_lineno])
        end
        catalog
      end

      private

      def read_version(source, number, **options)
        records, header = Reader.new(source, **options).read
        data_start = header ? 2 : 1
        records = records.map.with_index do |record, offset|
          record.with_lineno(data_start + offset)
        end
        @repository.version(
          records,
          header: header,
          number: number,
          data_start_lineno: data_start
        )
      end

      def normalize_pipeline(pipeline)
        case pipeline
        when Pipeline
          pipeline
        when Array
          Pipeline.new(pipeline)
        else
          raise ArgumentError,
                "pipeline must be a Pipeline or Array: #{pipeline.inspect}"
        end
      end

      def complete_records(records, source)
        reference = source.templates.first
        records.map do |record|
          record =
            case record
            when Record
              record
            when Array
              Record.new(record)
            else
              raise ArgumentError,
                    "record must be a Record or Array: #{record.inspect}"
            end
          if reference and record.size != reference.record.size
            raise ArgumentError,
                  "record width #{record.size} doesn't match " +
                  "#{reference.record.size}"
          end
          record
        end
      end

      def assert_line_in_window!(lineno, source)
        first = source.first_lineno || source.data_start_lineno
        last = source.last_lineno ? source.last_lineno + 1 : first
        unless lineno >= first and lineno <= last
          raise ArgumentError,
                "line #{lineno} is outside [#{first}, #{last}]"
        end
      end

      # Subtracts [remove_start, remove_stop) from a list of half-open
      # intervals.
      def subtract_interval(segments, remove_start, remove_stop)
        result = []
        segments.each do |start_lineno, stop_lineno|
          if remove_stop <= start_lineno or remove_start >= stop_lineno
            result << [start_lineno, stop_lineno]
          else
            result << [start_lineno, remove_start] if remove_start > start_lineno
            result << [remove_stop, stop_lineno] if remove_stop < stop_lineno
          end
        end
        result
      end

      # The surviving intervals of +template+ after removals, as Templates.
      def remove_at(template, selection)
        first = template.first_lineno
        stop = template.last_lineno + 1
        segments = [[first, stop]]
        selection.intervals(template).each do |remove_start, remove_stop|
          segments = subtract_interval(segments, remove_start, remove_stop)
          break if segments.empty?
        end

        segments.map do |start_lineno, stop_lineno|
          Template.new(template.record, start_lineno, stop_lineno - start_lineno)
        end
      end

      # Normalizes a line specification into half-open intervals within
      # +template+.
      class LineSelection
        MAX_CONGRUENCE_SPLITS = 100_000

        def initialize(lines, source)
          @source = source
          @lines = lines
        end

        def empty?
          @lines.nil? or (@lines.is_a?(Array) and @lines.empty?)
        end

        def intervals(template)
          first = template.first_lineno
          stop = template.last_lineno + 1
          case @lines
          when Integer
            [[@lines, @lines + 1]]
          when Range
            range_stop = @lines.end
            range_stop += 1 unless @lines.exclude_end?
            [[@lines.begin, range_stop]]
          when Congruence
            congruence_intervals(@lines, first, stop)
          when Array
            normalize_array(@lines)
          else
            raise ArgumentError,
                  "unsupported line specification: #{@lines.inspect}"
          end
        end

        private

        def normalize_array(lines)
          result = []
          index = 0
          while index < lines.size
            line = lines[index]
            if line.is_a?(Integer) and lines[index + 1].is_a?(Integer) and
               lines[index + 1] > line and
               contiguous_pair?(lines, index)
              result << [line, lines[index + 1]]
              index += 2
            else
              case line
              when Integer
                result << [line, line + 1]
              when Range
                range_stop = line.end
                range_stop += 1 unless line.exclude_end?
                result << [line.begin, range_stop]
              when Congruence
                raise ArgumentError,
                      "Congruence inside an Array isn't supported; " +
                      "pass it directly"
              else
                raise ArgumentError,
                      "unsupported line specification: #{line.inspect}"
              end
              index += 1
            end
          end
          result
        end

        def contiguous_pair?(lines, index)
          # A two-Integer Array is a half-open interval [start, stop).
          # Deleting both individual lines start and stop-1 is the same set,
          # so this reading is unambiguous.
          index.zero? and lines.size == 2
        end

        def congruence_intervals(congruence, first, stop)
          count = congruence.count_in(first, stop)
          if count > MAX_CONGRUENCE_SPLITS
            raise ArgumentError,
                  "refusing to delete #{count} lines from one run; " +
                  "delete by contiguous range instead"
          end
          result = []
          lineno = congruence.first_at_or_after(first, stop)
          while lineno and lineno < stop
            result << [lineno, lineno + 1]
            lineno = congruence.first_at_or_after(lineno + 1, stop)
          end
          result
        end
      end
    end
  end
end
