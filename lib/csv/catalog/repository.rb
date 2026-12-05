# frozen_string_literal: true

require_relative "version"

class CSV
  class Catalog
    # Builds immutable versions of a catalog.
    #
    # Logical line numbers are derived from record order: data records are
    # numbered consecutively starting at +data_start_lineno+, and the header
    # keeps its own line number from the original parse.
    class Repository
      attr_reader :catalog

      def initialize(catalog)
        @catalog = catalog
      end

      def version(records_or_templates, header: nil, number: nil,
                  data_start_lineno: 1)
        templates = build_templates(records_or_templates, data_start_lineno)
        Version.new(catalog, number, templates, header)
      end

      def build_templates(records_or_templates, data_start_lineno = 1)
        return [] if records_or_templates.empty?

        templates = []
        lineno = data_start_lineno
        records_or_templates.each do |item|
          case item
          when Template
            template = Template.new(item.record, lineno, item.count)
            lineno += item.count
          when Record
            template = Template.new(item.with_lineno(lineno), lineno, 1)
            lineno += 1
          else
            raise ArgumentError,
                  "expected Record or Template: #{item.inspect}"
          end

          if templates.last and templates.last.record == template.record
            previous = templates.pop
            template = Template.new(
              previous.record,
              previous.first_lineno,
              previous.count + template.count
            )
          end
          templates << template
        end
        templates
      end
    end
  end
end
