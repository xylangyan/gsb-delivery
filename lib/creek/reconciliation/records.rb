# frozen_string_literal: true

module Creek
  module Reconciliation
    RegisterEntry = Struct.new(:permanent_id, :order_no, :book_scope, :sheet_name, :row, keyword_init: true) do
      def key
        [permanent_id.to_s.strip, order_no.to_s.strip]
      end
    end

    # 发件登记: aligns worksheet permanent numbers with original order numbers.
    # Within one permanent number the original order number must be unique.
    class DispatchRegister
      attr_reader :entries, :table, :uniqueness_violations

      def initialize(table)
        @table = table
        @entries = []
        @uniqueness_violations = []
        build_entries
        validate_uniqueness
      end

      def self.load(path)
        new(Table.load(path))
      end

      def permanent_ids(role = nil)
        entries = role ? entries_for_role(role) : @entries
        entries.map { |entry| entry.permanent_id }.uniq
      end

      def entries_for_permanent(permanent_id)
        @entries.select { |entry| entry.permanent_id.to_s == permanent_id.to_s }
      end

      def entries_for_order(order_no)
        @entries.select { |entry| entry.order_no.to_s.strip == order_no.to_s.strip }
      end

      def entries_for_role(role)
        @entries.select { |entry| entry.book_scope.nil? || entry.book_scope == role.to_sym }
      end

      def order_numbers(role = nil)
        entries_for_role(role).map(&:order_no).uniq
      end

      def register_row_for(permanent_id)
        @table.rows.each_with_index.find do |row, _index|
          cell(row, :permanent_id).to_s == permanent_id.to_s
        end&.last
      end

      private

      def build_entries
        @table.rows.each_with_index do |row, index|
          permanent_id = cell(row, :permanent_id)
          order_no = cell(row, :order_no)
          next if permanent_id.to_s.strip.empty? && order_no.to_s.strip.empty?

          scope_text = cell(row, :book_scope)
          @entries << RegisterEntry.new(
            permanent_id: permanent_id.to_s.strip,
            order_no: order_no.to_s.strip,
            book_scope: Dictionary.book_role(scope_text),
            sheet_name: cell(row, :sheet_name).to_s.strip,
            row: index + 2
          )
        end
      end

      def validate_uniqueness
        grouped = @entries.group_by(&:permanent_id)
        grouped.each do |permanent_id, list|
          duplicates = list.group_by(&:order_no).select { |_order, items| items.size > 1 }
          duplicates.each do |order_no, items|
            @uniqueness_violations << {
              permanent_id: permanent_id,
              order_no: order_no,
              rows: items.map(&:row)
            }
          end
        end
      end

      def cell(row, canonical)
        header = @table.headers.find { |candidate| Dictionary.canonical_key(candidate) == canonical }
        header ? row[header] : nil
      end
    end

    ChangeItem = Struct.new(:id, :change_order_no, :order_no, :field, :field_key,
                            :jia_cell, :yi_cell, :note, :row, keyword_init: true)

    # 变动单: the round worklist. Each item names an original order and a field;
    # the reconciler must return the true worksheet identity and cell address in
    # both archives rather than trusting any claimed address.
    class ChangeOrder
      attr_reader :items, :table, :source_path

      def initialize(table, source_path = nil)
        @table = table
        @source_path = source_path
        @items = build_items
      end

      def self.load(path)
        new(Table.load(path), path)
      end

      private

      def build_items
        @table.rows.each_with_index.filter_map do |row, index|
          order_no = cell(row, :order_no)
          field_label = cell(row, :field)
          next if order_no.to_s.strip.empty? && field_label.to_s.strip.empty?

          id = cell(row, :item_id).to_s.strip
          id = "BD-#{format('%03d', index + 1)}" if id.empty?

          field_key = Dictionary.canonical_field(field_label)
          ChangeItem.new(
            id: id,
            change_order_no: id,
            order_no: order_no.to_s.strip,
            field: field_label.to_s.strip,
            field_key: field_key,
            jia_cell: CellRef.normalize(cell(row, :jia_cell)),
            yi_cell: CellRef.normalize(cell(row, :yi_cell)),
            note: cell(row, :note).to_s.strip,
            row: index + 2
          )
        end
      end

      def cell(row, canonical)
        header = @table.headers.find { |candidate| Dictionary.canonical_key(candidate) == canonical }
        header ? row[header] : nil
      end
    end

    SignoffRecord = Struct.new(:signoff_id, :action, :permanent_id, :order_no,
                               :retain_permanent_id, :cell, :value, :value_type,
                               :note, :row, keyword_init: true)

    # 签收记录 for a revision round. A revocation names the duplicate worksheet
    # permanent number; a retain directive names the original order number that
    # must survive; readable-cell rows supply supplementary evidence.
    class SignoffBook
      attr_reader :records, :source_paths

      def initialize(tables = [])
        @records = []
        @source_paths = []
        Array(tables).each { |table| append(table) }
      end

      def self.load(paths)
        book = new
        Array(paths).each do |path|
          table = Table.load(path)
          book.append(table, path)
        end
        book
      end

      def append(table, path = nil)
        @source_paths << path if path
        table.rows.each_with_index do |row, index|
          record = SignoffRecord.new(
            signoff_id: table_cell(table, row, :signoff_id).to_s.strip,
            action: normalize_action(table_cell(table, row, :action)),
            permanent_id: [
              table_cell(table, row, :revoke_permanent_id),
              table_cell(table, row, :permanent_id),
              table_cell(table, row, :retain_permanent_id)
            ].map { |value| value.to_s.strip }.reject(&:empty?).first.to_s,
            order_no: [table_cell(table, row, :retain_order_no), table_cell(table, row, :order_no)].map { |v| v.to_s.strip }.reject(&:empty?).first.to_s,
            retain_permanent_id: table_cell(table, row, :retain_permanent_id).to_s.strip,
            cell: CellRef.normalize(table_cell(table, row, :cell)),
            value: table_cell(table, row, :evidence_value).to_s,
            value_type: table_cell(table, row, :evidence_type).to_s.strip,
            note: table_cell(table, row, :note).to_s.strip,
            row: index + 2
          )
          @records << record
        end
        self
      end

      def revoked_permanent_ids
        @records.select { |record| record.action == :revoke && !record.permanent_id.empty? }
                .map(&:permanent_id).uniq
      end

      def retain_directives
        @records.select { |record| record.action == :retain || (!record.order_no.empty? && !record.retain_permanent_id.empty?) }
      end

      def evidence_cells
        @records.select { |record| record.action == :evidence && record.cell }
      end

      def applied?
        !@records.empty?
      end

      private

      def normalize_action(text)
        value = text.to_s
        return :revoke if value =~ /撤销|作废|吊销|revoke|cancel/i
        return :retain if value =~ /保留|留存|retain|keep/i
        return :evidence if value =~ /补证|可读|证据|evidence|cell/i

        :note
      end

      def table_cell(table, row, canonical)
        header = table.headers.find { |candidate| Dictionary.canonical_key(candidate) == canonical }
        header ? row[header] : nil
      end
    end
  end
end
