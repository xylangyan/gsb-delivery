# frozen_string_literal: true

require_relative "record"
require_relative "version"

class CSV
  class Catalog
    # Reads a source with Ruby CSV and captures FieldInfo data for each field.
    #
    # The source is parsed by CSV itself.  Capturing converters are installed
    # so empty fields (nil), quoting and logical line numbers keep their
    # ordinary CSV meaning.  The pipeline is not run here; it is evaluated
    # against stored records so edits can change line-dependent results.
    class Reader
      DEFAULT_OPTIONS = {
        headers: true,
        return_headers: false,
        skip_blanks: false,
        strip: false,
      }.freeze

      attr_reader :source, :options

      def initialize(source, **options)
        @source = source
        @options = DEFAULT_OPTIONS.merge(options)
      end

      def read
        rows = []
        quoted_by_line = {}
        header_quoted = {}
        headers = nil
        with_headers = options[:headers]

        csv_options = options.dup
        csv_options.delete(:converters)
        csv_options.delete(:header_converters)
        csv_options[:headers] = with_headers
        csv_options[:return_headers] = with_headers
        csv_options[:converters] = capture_converter(quoted_by_line)
        csv_options[:header_converters] =
          capture_header_converter(header_quoted, options[:header_converters])

        csv = CSV.new(source, **csv_options)
        csv.each do |row|
          if row.is_a?(CSV::Row)
            if row.header_row?
              headers = row.fields
            else
              lineno = csv.lineno
              rows << [row.fields, quoted_by_line[lineno] || [], lineno]
            end
          else
            lineno = csv.lineno
            rows << [row, quoted_by_line[lineno] || [], lineno]
          end
        end

        header_record = headers && Record.new(headers, header_quoted[1] || [], 1)
        records = rows.map do |fields, quoted, lineno|
          Record.new(fields, quoted, lineno)
        end
        [records, header_record]
      end

      private

      def capture_converter(quoted_by_line)
        lambda do |field, info|
          (quoted_by_line[info.line] ||= [])[info.index] = info.quoted?
          field
        end
      end

      def capture_header_converter(header_quoted, user_converter)
        capture = lambda do |field, info|
          (header_quoted[info.line] ||= [])[info.index] = info.quoted?
          field
        end
        return capture if user_converter.nil?
        [capture, user_converter]
      end
    end
  end
end
