# frozen_string_literal: true

require_relative "step"

class CSV
  class Catalog
    # A view of one catalog version with its pipeline.
    class Table
      attr_reader :catalog, :version, :pipeline, :columns

      def initialize(catalog, version, pipeline, columns = nil)
        @catalog = catalog
        @version = version
        @pipeline = pipeline
        @columns = columns
      end

      def number
        version.number
      end

      def header
        version.header
      end

      def header_record
        version.header
      end

      def templates
        version.templates
      end

      def records
        version.templates
      end

      # Enumerates records; for very large templates prefer +each_line+ or
      # the query API.
      def each(&block)
        version.each(&block)
      end

      def each_line(start_lineno = nil, stop_lineno = nil, &block)
        version.each_line(start_lineno, stop_lineno, &block)
      end

      def record_at(lineno)
        version.record_at(lineno)
      end

      # A logical record's original fields, as the parser delivered them.
      def original_fields(lineno)
        record = record_at(lineno)
        record and record.fields.dup
      end

      def size
        version.size
      end

      def query
        Query.new(self)
      end
      def inspect_line(lineno, index = nil)
        query.inspect_line(lineno, index)
      end

      def count(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                by_value: false, &matcher)
        query.count(level, index: index,
                           start_lineno: start_lineno,
                           stop_lineno: stop_lineno,
                           by_value: by_value,
                           &matcher)
      end
      alias_method :tally, :count

      def group(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                by_value: false, &matcher)
        query.group(level, index: index,
                           start_lineno: start_lineno,
                           stop_lineno: stop_lineno,
                           by_value: by_value,
                           &matcher)
      end

      def find(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
               &matcher)
        query.find(level, index: index,
                          start_lineno: start_lineno,
                          stop_lineno: stop_lineno,
                          &matcher)
      end

      def find_all(level = nil, index: nil, start_lineno: nil, stop_lineno: nil,
                   limit: nil, &matcher)
        query.find_all(level, index: index,
                              start_lineno: start_lineno,
                              stop_lineno: stop_lineno,
                              limit: limit,
                              &matcher)
      end

      # Converts a single record with the pipeline.
      def convert(record)
        fields = record.fields.collect.with_index do |field, index|
          pipeline.call(field, info_for(record, index), field, nil)
        end
        record.class.new(fields, record.quoted, record.lineno)
      end

      def info_for(record, index)
        CSV::FieldInfo.new(
          index,
          record.lineno,
          header_for(index),
          record.quoted?(index)
        )
      end

      def header_for(index)
        header and header.fields[index]
      end
    end
  end
end
