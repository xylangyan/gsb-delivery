# frozen_string_literal: true

require_relative "row"
require_relative "table"

class CSV
  # = Physical occurrence support for repeated headers
  #
  # Reconciliation CSV files frequently carry two columns with the same
  # display name; for example two columns both called +"备注"+: the first
  # records the old ledger and the second is reserved for the supplier's
  # back-fill.  Ordinary name-based access always resolves to the first
  # matching header, so writing `row["备注"] = value` updates the old-ledger
  # slot instead of the back-fill slot.
  #
  # \CSV::Physical works from the *physical* structure of the source:
  # - Every column is identified by its zero-based position in the header
  #   record and by its ordinal among the columns that share a display name.
  # - Every record keeps the real field tokens observed while parsing, so a
  #   slot that was never written (a short record whose tail omits the last
  #   column) is distinguishable from a slot that was written as an explicit
  #   empty text (a trailing separator or a quoted +""+).
  # - Header converters, case normalization and column aliases only change
  #   display names.  Resolution maps a display occurrence back to the
  #   original physical index; all reads and writes use that integer index.
  #
  # The layer is additive: existing code that uses \CSV::Row or \CSV::Table
  # with ordinary unique column names is unaffected.
  #
  # == Example
  #
  #   source = "备注,数量,备注\n旧账一,10,原回填\n旧账二,7\n旧账三,3,\"\"\n"
  #   sheet = CSV::Physical::Sheet.parse(source)
  #   target = sheet.resolve("备注", occurrence: 2)
  #   target.index # => 2 (the physical back-fill column, after 数量)
  #
  #   sheet.update(1, target, "带 \"引号\" 和\n真实换行")
  #   sheet.update(2, target, "尾部新增短批注")
  #   sheet.update(3, target, "") # explicit clear
  #
  #   csv = sheet.to_csv          # re-readable by the back-fill party
  #   sheet.write("backfill.csv")
  #   sheet.manifest               # physical column + original record numbers
  #
  #   next_round = CSV::Physical::Sheet.parse(CSV.read("returned.csv"))
  #   comparison = sheet.compare(next_round)
  #   comparison.changes           # slot-level transitions
  module Physical
    # Raised when a physical column specifier cannot be resolved.
    class ColumnNotFound < KeyError
    end

    # Raised when an original record number does not exist.
    class RecordNotFound < KeyError
    end

    # The observed state of one physical slot in one record.
    #
    # The +state+ is one of:
    # - +:missing+:: the physical record did not contain a token for this
    #   slot (the tail column was not written at all).
    # - +:empty+:: the slot was present but carried no text (a bare trailing
    #   separator or an explicit quoted empty string).
    # - +:value+:: the slot carried a non-empty value.
    class Slot
      attr_reader :index, :header, :raw_header, :value, :raw_value

      def initialize(index:, header:, raw_header:, value:, raw_value:, provided:)
        @index = index
        @header = header
        @raw_header = raw_header
        @value = value
        @raw_value = raw_value
        @provided = provided
      end

      # Returns +true+ if the physical record contained a token at this index.
      def present?
        @provided
      end

      # Returns +true+ if the slot was provided but is empty text.
      def explicit_empty?
        @provided && blank?(@value)
      end

      # Returns +true+ if the slot was not present in the physical record.
      def missing?
        !@provided
      end

      # Returns the slot state as one of +:missing+, +:empty+, +:value+.
      def state
        return :missing unless @provided

        blank?(@value) ? :empty : :value
      end

      # Alias for <tt>state == :empty</tt>.
      def empty?
        state == :empty
      end

      def to_h
        {
          index: @index,
          header: @header,
          raw_header: @raw_header,
          state: state,
          present: @provided,
          explicit_empty: explicit_empty?,
          value: @value,
          raw_value: @raw_value,
        }
      end

      def inspect
        "#<#{self.class} index=#{@index} state=#{state.inspect} value=#{@value.inspect}>"
      end

      private

      def blank?(value)
        value.nil? || (value.is_a?(String) && value.empty?)
      end
    end

    # A physical column descriptor: its zero-based position, its display and
    # original header names, and its occurrence ordinal among columns sharing
    # the same display name.
    class Column
      attr_reader :index, :name, :raw_name, :occurrence, :occurrence_count

      def initialize(index, name, raw_name, occurrence, occurrence_count)
        @index = index
        @name = name
        @raw_name = raw_name
        @occurrence = occurrence
        @occurrence_count = occurrence_count
      end

      # Returns +true+ when another physical column shares this display name.
      def duplicate?
        @occurrence_count > 1
      end

      # Returns a stable human-readable spec such as +"备注#2"+.
      def spec
        @occurrence_count > 1 ? "#{@name}##{@occurrence}" : @name.to_s
      end

      def to_h
        {
          index: @index,
          name: @name,
          raw_name: @raw_name,
          occurrence: @occurrence,
          occurrence_count: @occurrence_count,
          spec: spec,
        }
      end

      def inspect
        "#<#{self.class} index=#{@index} name=#{@name.inspect} " \
          "raw_name=#{@raw_name.inspect} occurrence=#{@occurrence}/#{@occurrence_count}>"
      end
    end

    # One recorded edit against a physical slot.
    class Change
      attr_reader :record_number, :row_index, :source_line, :column,
                  :kind, :before, :after, :old_value, :new_value

      def initialize(record:, column:, before_slot:, after_slot:, kind:)
        @record_number = record.number
        @row_index = record.index
        @source_line = record.source_line
        @column = column
        @before = before_slot
        @after = after_slot
        @old_value = before_slot.value
        @new_value = after_slot.value
        @kind = kind
      end

      def to_h
        {
          record_number: @record_number,
          row_index: @row_index,
          source_line: @source_line,
          physical_column: @column.to_h,
          kind: @kind,
          before_state: @before.state,
          after_state: @after.state,
          old_value: @old_value,
          new_value: @new_value,
        }
      end
    end

    # A single slot-level transition between two rounds.
    class SlotChange
      attr_reader :record_number, :column_index, :column_name, :before, :after

      def initialize(record_number:, column_index:, column_name:, before:, after:)
        @record_number = record_number
        @column_index = column_index
        @column_name = column_name
        @before = before
        @after = after
      end

      # Classifies the transition.
      #
      # Possible kinds: +:unchanged+, +:filled_missing+ (a tail slot that was
      # never written gained text), +:provided_empty+ (a missing slot became an
      # explicit empty), +:filled_empty+ (explicit empty gained text),
      # +:cleared+ (a value became explicit empty), +:updated+ (value to
      # value), +:empty_rewritten+ (explicit empty representation changed),
      # +:removed+ (a provided slot disappeared), or +:changed+.
      def kind
        return :unchanged if same?
        return :removed if @after.state == :missing

        case [@before.state, @after.state]
        when [:missing, :value]
          :filled_missing
        when [:missing, :empty]
          :provided_empty
        when [:empty, :value]
          :filled_empty
        when [:value, :empty]
          :cleared
        when [:value, :value]
          :updated
        when [:empty, :empty]
          :empty_rewritten
        else
          :changed
        end
      end

      def changed?
        kind != :unchanged
      end

      # Returns +true+ for an explicit value-to-empty clear.
      def cleared?
        kind == :cleared
      end

      # Returns +true+ when the after-round slot is an explicit empty text.
      def explicit_empty_after?
        @after.explicit_empty?
      end

      # Returns +true+ when the before-round slot was not provided at all.
      def absent_before?
        @before.missing?
      end

      def to_h
        {
          record_number: @record_number,
          column_index: @column_index,
          column_name: @column_name,
          kind: kind,
          changed: changed?,
          before: @before.to_h,
          after: @after.to_h,
        }
      end

      private

      def same?
        @before.state == @after.state &&
          @before.value == @after.value &&
          @before.present? == @after.present?
      end
    end

    # The slot-level comparison between two sheets (rounds).
    class Comparison
      attr_reader :before, :after, :slot_changes

      def initialize(before_sheet, after_sheet)
        @before = before_sheet
        @after = after_sheet
        @slot_changes = build_slot_changes
      end

      # Returns only the transitions that changed.
      def changes
        @slot_changes.reject { |change| !change.changed? }
      end

      def changed?
        !changes.empty?
      end

      # Original record numbers that have at least one changed slot.
      def changed_record_numbers
        changes.map(&:record_number).uniq.sort
      end

      # Physical column indices that have at least one changed slot.
      def changed_column_indices
        changes.map(&:column_index).uniq.sort
      end

      # Finds the transition for +record_number+ and physical +column_index+.
      def slot_change(record_number, column_index)
        @slot_changes.find do |change|
          change.record_number == record_number && change.column_index == column_index
        end
      end

      def each(&block)
        return enum_for(__method__) unless block_given?

        @slot_changes.each(&block)
        self
      end

      def to_h
        {
          changed: changed?,
          changed_record_numbers: changed_record_numbers,
          changed_column_indices: changed_column_indices,
          slot_changes: @slot_changes.map(&:to_h),
        }
      end

      private

      def build_slot_changes
        result = []
        before_records = @before.records_by_number
        after_records = @after.records_by_number
        record_numbers = (before_records.keys | after_records.keys).sort

        record_numbers.each do |record_number|
          before_record = before_records[record_number]
          after_record = after_records[record_number]
          column_count = [@before.columns.size, @after.columns.size].max

          column_count.times do |index|
            before_slot = before_record ? before_record.slot(index) : missing_slot(@before, index)
            after_slot = after_record ? after_record.slot(index) : missing_slot(@after, index)
            column_name = @after.column_at(index)&.name || @before.column_at(index)&.name
            result << SlotChange.new(
              record_number: record_number,
              column_index: index,
              column_name: column_name,
              before: before_slot,
              after: after_slot,
            )
          end
        end
        result
      end

      def missing_slot(sheet, index)
        column = sheet.column_at(index)
        Slot.new(
          index: index,
          header: column&.name,
          raw_header: column&.raw_name,
          value: nil,
          raw_value: nil,
          provided: false,
        )
      end
    end

    # One data record (never the header record) with its physical evidence.
    class Record
      attr_reader :sheet, :row, :raw_fields, :number, :index, :source_line

      def initialize(sheet, row, raw_fields, number:, index:, source_line:)
        @sheet = sheet
        @row = row
        @raw_fields = raw_fields
        @number = number
        @index = index
        @source_line = source_line
        @provided_overrides = {}
      end

      # Returns the Slot for a physical column specifier (Column or integer).
      def slot(column_or_index)
        index = column_or_index.is_a?(Column) ? column_or_index.index : Integer(column_or_index)
        column = @sheet.column_at(index)

        provided = if @provided_overrides.key?(index)
          @provided_overrides[index]
        elsif @raw_fields
          index < @raw_fields.size
        else
          @row.headers.size > index
        end

        Slot.new(
          index: index,
          header: @row.headers[index] || column&.name,
          raw_header: column&.raw_name,
          value: @row[index],
          raw_value: @raw_fields&.at(index),
          provided: provided,
        )
      end

      # Marks a physical slot as explicitly provided after an in-memory edit.
      def mark_provided(index)
        @provided_overrides[index] = true
      end

      # Returns the live value at a physical index.
      def value_at(index)
        @row[index]
      end

      def to_h
        {
          record_number: @number,
          row_index: @index,
          source_line: @source_line,
          fields: @row.fields,
          raw_fields: @raw_fields,
          slots: @sheet.columns.map { |column| slot(column).to_h },
        }
      end

      def inspect
        "#<#{self.class} number=#{@number} row=#{@row.inspect}>"
      end
    end

    # A physical-occurrence-aware view of a parsed CSV table.
    #
    # Use ::parse for a String or IO and ::load for a path.  Resolve the
    # target column with #resolve, edit records with #update, export with
    # #to_csv or #write, and compare rounds with #compare.
    class Sheet
      attr_reader :table, :records, :columns, :raw_headers, :display_headers,
                  :options, :changes, :name_normalizer

      # Parses +source+ (a String or IO) with physical evidence retained.
      def self.parse(source, **options)
        new(source, **options)
      end

      # Reads a CSV file from +path+ and builds a Sheet.
      def self.load(path, **options)
        content = File.read(path)
        new(content, source_path: path, **options)
      end

      # Compares two sheets, CSV strings, or paths.
      def self.compare(before, after, **options)
        before_sheet = coerce_sheet(before, options)
        after_sheet = coerce_sheet(after, options)
        Comparison.new(before_sheet, after_sheet)
      end

      def self.coerce_sheet(source, options = {})
        return source if source.is_a?(Sheet)

        if source.is_a?(String) && File.exist?(source) && source =~ /\.(csv|txt)$/i
          load(source, **options)
        elsif source.respond_to?(:read)
          parse(source, **options)
        else
          parse(source, **options)
        end
      end

      def initialize(source = nil, source_path: nil, name_normalizer: nil, **options)
        @options = options
        @source_path = source_path
        @name_normalizer = build_normalizer(name_normalizer)
        @changes = []
        @records = []

        if source.nil?
          initialize_empty
        else
          parse_source(source, options)
        end
      end

      # Returns the Column for +spec+, which may be:
      # - an Integer physical index (negative counts backward);
      # - a CSV::Physical::Column;
      # - a String header name (first physical occurrence);
      # - a String spec such as +"备注#2"+ or +"备注[2]"+;
      # - an Array <tt>[name, occurrence]</tt>;
      # - a Hash <tt>{name: ..., occurrence: ...}</tt>;
      # - a header name with a positional or keyword occurrence:
      #   <tt>resolve("备注", 2)</tt> or
      #   <tt>resolve(name: "备注", occurrence: 2)</tt>.
      def resolve(spec = nil, positional_occurrence = nil, **options)
        if spec.is_a?(Column)
          return spec if @columns.include?(spec)

          return column_at(spec.index)
        end

        if spec.is_a?(Integer)
          return column_at(spec)
        end

        requested_name, requested_occurrence = extract_spec(spec, positional_occurrence, options)
        requested_occurrence ||= 1
        indices = matching_indices(requested_name)
        raise ColumnNotFound, "no physical column matches #{requested_name.inspect}" if indices.empty?

        chosen = indices[requested_occurrence - 1]

        if chosen.nil?
          raise ColumnNotFound,
                "column #{requested_name.inspect} has only #{indices.size} physical " \
                "occurrence(s), requested occurrence #{requested_occurrence}"
        end

        column_at(chosen)
      end
      alias_method :column, :resolve

      # Returns all Columns matching +header_name+, in physical order.
      def resolve_all(header_name)
        matching_indices(header_name).map { |index| column_at(index) }
      end

      # Returns the Column at zero-based physical +index+ (negative allowed).
      def column_at(index)
        @columns[index]
      end

      # Returns the original data Record for the 1-based original record number.
      def record(number)
        found = records_by_number[Integer(number)]
        raise RecordNotFound, "no record with original number #{number.inspect}" unless found

        found
      end
      alias_method :[], :record

      def records_by_number
        @records_by_number ||= @records.to_h { |record| [record.number, record] }
      end

      # Updates the physical slot identified by +column_spec+ in the record with
      # original number +record_number+; returns the recorded Change.
      def update(record_number, column_spec, value)
        record = record(record_number)
        column = resolve(column_spec)
        before_slot = record.slot(column)

        record.row[column.index] = value
        record.mark_provided(column.index)

        after_slot = record.slot(column)
        kind = classify_change(before_slot, after_slot, value)
        change = Change.new(
          record: record,
          column: column,
          before_slot: before_slot,
          after_slot: after_slot,
          kind: kind,
        )
        @changes << change
        change
      end

      # Applies a batch of edits.  Each entry is either
      # <tt>[record_number, column_spec, value]</tt> or a Hash with keys
      # +record_number+, +column+ (or +column_spec+), and +value+.
      def apply(edits)
        edits.map do |edit|
          if edit.is_a?(Hash)
            record_number = edit[:record_number] || edit["record_number"]
            column_spec = edit[:column] || edit[:column_spec] ||
                          edit["column"] || edit["column_spec"]
            value = edit.key?(:value) ? edit[:value] : edit["value"]
            update(record_number, column_spec, value)
          else
            update(edit[0], edit[1], edit[2])
          end
        end
      end

      # Returns the table backing this sheet.
      def to_table
        @table
      end

      # Renders the sheet as a re-readable CSV String.
      #
      # By default the original physical header tokens are written (header
      # conversion remains a display-only concern); pass
      # +header_source: :display+ to write the converted display headers.
      def to_csv(write_headers: true, header_source: :raw, **options)
        generate_options = { row_sep: "\n" }.merge(options)
        CSV.generate(**generate_options) do |csv|
          csv << export_headers(header_source) if write_headers
          @records.each { |record| csv << record.row.fields }
        end
      end
      alias_method :to_s, :to_csv

      # Writes the re-readable CSV to +path+ and returns +path+.
      def write(path, **options)
        File.write(path, to_csv(**options))
        path
      end

      # Compares this round with +other+ (a Sheet, CSV String, IO, or path).
      def compare(other, **options)
        Comparison.new(self, coerce_round(other, options))
      end

      # Returns a state snapshot of every record/column slot.
      def snapshot
        @records.to_h do |record|
          [record.number, @columns.to_h { |column| [column.index, record.slot(column).to_h] }]
        end
      end

      # Returns the deliverable manifest: the re-readable CSV is produced by
      # #to_csv/#write; this hash reports the modified physical column(s) and
      # the original record numbers touched by the edits recorded on this
      # sheet.
      def manifest(targets = [])
        target_columns = targets.map { |spec| resolve(spec) }
        touched_columns = @changes.map(&:column).uniq(&:index)
        reported_columns = target_columns.empty? ? touched_columns : target_columns

        {
          format: "csv-physical-backfill/v1",
          source_path: @source_path,
          record_count: @records.size,
          physical_columns: @columns.map(&:to_h),
          target_columns: reported_columns.map(&:to_h),
          modified_physical_column: reported_columns.size == 1 ? reported_columns.first.to_h : reported_columns.map(&:to_h),
          record_numbers: @changes.map(&:record_number).uniq.sort,
          change_count: @changes.size,
          changes: @changes.map(&:to_h),
        }
      end

      def each(&block)
        return enum_for(__method__) unless block_given?

        @records.each(&block)
        self
      end

      include Enumerable

      private

      def parse_source(source, options)
        parse_options = options.dup
        parse_options[:headers] = true unless parse_options.key?(:headers)
        parse_options[:return_headers] = true
        parse_options[:unconverted_fields] = true

        csv = CSV.new(source, **parse_options)
        header_row = nil
        data_rows = []
        record_ordinal = 0

        csv.each do |row|
          record_ordinal += 1
          if row.header_row?
            header_row = row
          else
            data_rows << [row, record_ordinal]
          end
        end

        @display_headers = header_row ? header_row.headers : csv.parser.headers
        @raw_headers = extract_raw_headers(header_row)

        @columns = build_columns
        @table = CSV::Table.new(data_rows.map(&:first), headers: @display_headers)
        @records = data_rows.each_with_index.map do |(row, ordinal), index|
          raw_fields = row.respond_to?(:unconverted_fields) ? row.unconverted_fields : nil
          Record.new(
            self,
            row,
            raw_fields,
            number: index + 1,
            index: index,
            source_line: ordinal,
          )
        end
        @records_by_number = nil
      end

      def initialize_empty
        @display_headers = []
        @raw_headers = []
        @columns = []
        @table = CSV::Table.new([])
      end

      def extract_raw_headers(header_row)
        return @display_headers.dup unless header_row

        raw = header_row.respond_to?(:unconverted_fields) ? header_row.unconverted_fields : nil
        raw = header_row.fields if raw.nil? || raw.empty?
        raw.each_with_index.map { |value, index| value || @display_headers[index] }
      end

      def build_columns
        @display_headers.each_with_index.map do |display_name, index|
          same_indices = matching_indices(display_name, use_normalizer: false)
          occurrence = same_indices.index(index) + 1
          Column.new(
            index,
            display_name,
            @raw_headers[index],
            occurrence,
            same_indices.size,
          )
        end
      end

      def extract_spec(spec, positional_occurrence, options)
        keyword_name = options[:name] || options[:header] ||
                       options["name"] || options["header"]
        keyword_occurrence = options[:occurrence] || options[:ordinal] ||
                             options["occurrence"] || options["ordinal"]

        if spec.is_a?(Hash)
          name = spec[:name] || spec[:header] || spec["name"] || spec["header"]
          occurrence = spec[:occurrence] || spec[:ordinal] ||
                       spec["occurrence"] || spec["ordinal"] ||
                       positional_occurrence || keyword_occurrence
          return [name, occurrence]
        end

        if spec.is_a?(Array)
          name = spec[0] || keyword_name
          occurrence = spec[1] || positional_occurrence || keyword_occurrence
          return [name, occurrence]
        end

        name = spec || keyword_name
        occurrence = keyword_occurrence || positional_occurrence

        if name.is_a?(String) &&
           (match = name.match(/\A(.+?)[#\[](\d+)\]?\z/))
          name = match[1]
          occurrence ||= match[2].to_i
        end

        [name, occurrence]
      end

      def matching_indices(requested_name, use_normalizer: true)
        normalizer = use_normalizer ? @name_normalizer : nil
        @display_headers.each_with_index.select do |display_name, index|
          header_matches?(display_name, requested_name, normalizer) ||
            header_matches?(@raw_headers[index], requested_name, normalizer)
        end.map(&:last)
      end

      def header_matches?(candidate, requested, normalizer)
        return false if candidate.nil? || requested.nil?

        return true if candidate == requested
        return true if candidate.to_s == requested.to_s

        if normalizer
          normalized_candidate = normalizer.call(candidate)
          normalized_requested = normalizer.call(requested)
          return true if normalized_candidate == normalized_requested
          return true if normalized_candidate.to_s == normalized_requested.to_s
        end

        false
      end

      def build_normalizer(normalizer)
        return nil if normalizer.nil?
        return normalizer if normalizer.respond_to?(:call)

        case normalizer.to_sym
        when :downcase
          ->(value) { value.to_s.downcase }
        when :upcase
          ->(value) { value.to_s.upcase }
        when :strip
          ->(value) { value.to_s.strip }
        when :downcase_strip, :normalize
          ->(value) { value.to_s.strip.downcase }
        else
          raise ArgumentError, "unsupported name normalizer: #{normalizer.inspect}"
        end
      end

      def classify_change(before_slot, after_slot, value)
        before_state = before_slot.state
        after_state = after_slot.state

        if after_state == :value
          case before_state
          when :missing then :filled_missing
          when :empty then :filled_empty
          else :updated
          end
        elsif value.nil? || (value.is_a?(String) && value.empty?)
          :cleared
        else
          :updated
        end
      end

      def export_headers(header_source)
        case header_source
        when :raw
          @raw_headers.map { |header| header.nil? ? "" : header }
        when :display
          @display_headers
        else
          raise ArgumentError, "header_source must be :raw or :display, got #{header_source.inspect}"
        end
      end

      def coerce_round(other, options)
        return other if other.is_a?(Sheet)

        if other.respond_to?(:read)
          Sheet.parse(other, **options)
        elsif other.is_a?(String) && File.exist?(other)
          Sheet.load(other, **options)
        else
          Sheet.parse(other, **options)
        end
      end
    end

    # Convenience entry points on CSV::Physical.
    def self.parse(source, **options)
      Sheet.parse(source, **options)
    end

    def self.load(path, **options)
      Sheet.load(path, **options)
    end

    def self.compare(before, after, **options)
      Sheet.compare(before, after, **options)
    end
  end

  # Top-level convenience: CSV.physical(source) -> CSV::Physical::Sheet.
  def self.physical(source = nil, path: nil, **options)
    if path
      Physical::Sheet.load(path, **options)
    else
      Physical::Sheet.parse(source, **options)
    end
  end

  # Domain-facing aliases for the reconciliation and supplier back-fill
  # workflow; both resolve to CSV::Physical::Sheet.
  Reconciliation = Physical::Sheet
  Backfill = Physical::Sheet
end
