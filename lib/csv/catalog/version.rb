# frozen_string_literal: true

require_relative "record"

class CSV
  class Catalog
    # A run of identical logical records.
    #
    # +count+ may be in the hundreds of millions; individual record numbers
    # are derived arithmetically from +first_lineno+.
    class Template
      attr_reader :record, :first_lineno, :count

      def initialize(record, first_lineno, count)
        @record = record
        @first_lineno = first_lineno
        @count = count
        freeze
      end

      def size
        count
      end

      def last_lineno
        first_lineno + count - 1
      end

      def empty?
        count <= 0
      end

      def include_lineno?(lineno)
        lineno >= first_lineno and lineno <= last_lineno
      end

      def record_at(lineno)
        return nil unless include_lineno?(lineno)
        record.with_lineno(lineno)
      end

      # [+offset+, +length+)
      def slice(offset, length)
        return nil if length <= 0
        if offset < 0 or offset + length > count
          raise ArgumentError,
                "slice out of bounds: offset=#{offset}, length=#{length}, " +
                "count=#{count}"
        end
        self.class.new(record, first_lineno + offset, length)
      end

      def shifted(shift)
        return self if shift.zero?
        self.class.new(record, first_lineno + shift, count)
      end

      def ==(other)
        other.is_a?(self.class) and
          record == other.record and
          first_lineno == other.first_lineno and
          count == other.count
      end
      alias_method :eql?, :==

      def hash
        [self.class, record, first_lineno, count].hash
      end
    end

    # An immutable snapshot of a catalog.
    class Version
      attr_reader :catalog, :number, :templates, :header

      def initialize(catalog, number, templates, header)
        @catalog = catalog
        @number = number
        @templates = templates.reject(&:empty?).freeze
        @header = header
        freeze
      end

      def records
        templates
      end

      def blank?
        templates.empty?
      end

      def empty?
        templates.empty?
      end

      def size
        templates.sum(&:count)
      end

      def first_lineno
        templates.empty? ? nil : templates.first.first_lineno
      end

      def last_lineno
        templates.empty? ? nil : templates.last.last_lineno
      end

      # The logical line at which data records begin.  The header keeps line
      # 1 and is never moved by edits.
      def data_start_lineno
        if header.nil?
          1
        elsif first_lineno and first_lineno < 2
          first_lineno
        else
          2
        end
      end

      def template_at(lineno)
        templates.bsearch do |template|
          template.last_lineno >= lineno
        end
      end

      def record_at(lineno)
        template = template_at(lineno)
        template and template.record_at(lineno)
      end

      def each
        return enum_for(__method__) unless block_given?
        templates.each do |template|
          template.count.times do |offset|
            yield template.record.with_lineno(template.first_lineno + offset)
          end
        end
        self
      end

      # Yields records in [start_lineno, stop_lineno).
      def each_line(start_lineno, stop_lineno)
        return enum_for(__method__, start_lineno, stop_lineno) unless block_given?
        templates.each do |template|
          start_at = [template.first_lineno, start_lineno].max
          stop_at = [template.last_lineno + 1, stop_lineno].min
          next if stop_at <= start_at
          (start_at...stop_at).each do |lineno|
            yield template.record.with_lineno(lineno)
          end
        end
        self
      end

      # Splits templates at +lineno+, returning [before, after].
      def split_at(lineno)
        before = []
        after = []
        templates.each do |template|
          if lineno <= template.first_lineno
            after << template
          elsif lineno > template.last_lineno
            before << template
          else
            offset = lineno - template.first_lineno
            before << template.slice(0, offset) if offset > 0
            after << template.slice(offset, template.count - offset)
          end
        end
        [before, after]
      end

      def shifted(shift)
        return self if shift.zero?
        self.class.new(
          catalog,
          number,
          templates.map {|template| template.shifted(shift) },
          header
        )
      end
    end
  end
end
