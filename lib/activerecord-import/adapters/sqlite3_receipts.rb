# frozen_string_literal: true

module ActiveRecord::Import
  # Raised when the database-reported effect of a receipt-guarded write does not
  # match the decision the ordered receipt fold made. This never happens when the
  # revision guard and the input ordering are honoured; it guards against the
  # batch writer and the fold disagreeing.
  class ReceiptVerificationError < StandardError
  end

  # One per-incoming-item receipt for an optional SQLite receipt import.
  #
  # +status+ is one of:
  # * +:inserted+  - no in-use row matched the business key, so a row was created
  # * +:updated+   - the incoming revision was greater than the matched row's
  #                   current revision, so the matched row was written
  # * +:skipped+   - the incoming revision was not greater than the revision the
  #                   matched row had when this item's turn came
  #
  # The receipt carries the matched database primary key (+id+), the revision
  # carried by the incoming item (+incoming_revision+), the revision the matched
  # in-use row had at the moment this item was decided (+current_revision+) and,
  # for inserted/updated receipts, the revision this item wrote
  # (+written_revision+), which can be re-queried to audit the write.
  class RowReceipt
    STATUSES = %i[inserted updated skipped].freeze

    attr_reader :index, :status, :key, :incoming_revision,
                :current_revision, :written_revision, :reason, :fold_key

    attr_writer :id

    def initialize(index:, status:, id: nil, key: {}, incoming_revision: nil,
                   current_revision: nil, written_revision: nil, reason: nil, fold_key: nil)
      @index = index
      @status = status.to_sym
      @id = id
      @key = key
      @incoming_revision = incoming_revision
      @current_revision = current_revision
      @written_revision = written_revision
      @reason = reason
      @fold_key = fold_key
    end

    # 1-based input position, matching the order the rows were passed to import.
    def position
      index + 1
    end

    def id
      @id
    end

    # Common aliases for callers that prefer domain vocabulary.
    def action
      status
    end

    alias_method :result, :status
    alias_method :kind, :status

    def primary_key
      id
    end

    alias_method :pk, :id

    def sequence
      index
    end

    alias_method :seq, :index
    alias_method :row_index, :index

    # The revision carried by the incoming item.
    def revision
      incoming_revision
    end

    def inserted?
      status == :inserted
    end

    def updated?
      status == :updated
    end

    def skipped?
      status == :skipped
    end

    def written?
      inserted? || updated?
    end

    def to_h
      {
        index: index,
        position: position,
        status: status,
        action: status,
        id: id,
        primary_key: id,
        pk: id,
        key: key,
        incoming_revision: incoming_revision,
        current_revision: current_revision,
        written_revision: written_revision,
        reason: reason
      }
    end
    alias_method :to_hash, :to_h

    # Hash-like access so receipts can be consumed as +receipts[i][:status]+ or
    # +receipts[i]["written_revision"]+ as well as through reader methods.
    ACCESS_ALIASES = {
      "index" => :index,
      "position" => :position,
      "sequence" => :index,
      "seq" => :index,
      "row_index" => :index,
      "status" => :status,
      "action" => :status,
      "result" => :status,
      "kind" => :status,
      "id" => :id,
      "primary_key" => :id,
      "pk" => :id,
      "matched_id" => :id,
      "key" => :key,
      "key_values" => :key,
      "revision" => :incoming_revision,
      "incoming_revision" => :incoming_revision,
      "current" => :current_revision,
      "current_revision" => :current_revision,
      "written" => :written_revision,
      "written_revision" => :written_revision,
      "reason" => :reason
    }.freeze

    def [](name)
      canonical = ACCESS_ALIASES[name.to_s] || name.to_sym
      hash = to_h
      return hash[canonical] if hash.key?(canonical)

      instance_variable_get(:"@#{canonical}")
    end

    def inspect
      "#<#{self.class.name} index=#{index} position=#{position} status=#{status} " \
        "id=#{id.inspect} key=#{key.inspect} incoming_revision=#{incoming_revision.inspect} " \
        "current_revision=#{current_revision.inspect} written_revision=#{written_revision.inspect}>"
    end
  end

  # Normalizes the +receipts+ option into the SQL pieces the ordered fold and the
  # guarded batch upsert need.
  class SQLite3ReceiptConfig
    KNOWN_COLLATIONS = %w[BINARY NOCASE RTRIM].freeze

    attr_reader :key_columns, :collations, :active_predicate,
                :revision_column, :update_columns

    def self.normalize(options, receipt_option)
      new(options, receipt_option)
    end

    def initialize(options, receipt_option)
      cfg = receipt_option.is_a?(Hash) ? receipt_option.dup : {}
      odu = options[:on_duplicate_key_update]
      odu = odu.is_a?(Hash) ? odu : {}

      @key_columns = string_columns(
        cfg[:key_columns] || cfg[:key] || cfg[:match_columns] || cfg[:match] ||
          cfg[:conflict_target] || odu[:conflict_target]
      )

      @collations = normalize_collations(cfg[:collations] || cfg[:collation] || cfg[:nocase_columns])

      @active_predicate = cfg[:active_predicate] || cfg[:index_predicate] ||
                          cfg[:where] || cfg[:predicate] || odu[:index_predicate]

      active_column = cfg[:active_column] || cfg[:retired_column] || cfg[:retirement_column]
      if active_column.present? && @active_predicate.blank?
        @active_predicate = "#{quote_identifier(active_column)} IS NULL"
      end

      @revision_column = (cfg[:revision_column] || cfg[:revision] ||
                           cfg[:revision_key] || options[:revision_column] ||
                           odu[:revision_column] || odu[:revision]).to_s

      @update_columns = string_columns(cfg[:update_columns] || cfg[:write_columns] || cfg[:columns])
    end

    def validate!(column_names, primary_key)
      raise ArgumentError, "receipts requires :revision_column to name the monotonic revision column" if revision_column.blank?

      if key_columns.empty?
        raise ArgumentError, "receipts requires :key_columns (or on_duplicate_key_update.conflict_target) " \
                             "naming the business key matched against in-use rows"
      end

      available = column_names.map(&:to_s)
      missing = (key_columns + [revision_column]).reject { |name| available.include?(name) }
      raise ActiveRecord::Import::MissingColumnError.new(missing.first, 0) if missing.any?

      pk = Array(primary_key).map(&:to_s)
      @update_columns = available.reject { |name| pk.include?(name) } if @update_columns.empty?
      missing_updates = @update_columns.reject { |name| available.include?(name) }
      raise ActiveRecord::Import::MissingColumnError.new(missing_updates.first, 0) if missing_updates.any?

      collations.each do |column, collation|
        unless key_columns.include?(column)
          raise ArgumentError, "receipts collation for #{column.inspect} must be on a key column #{key_columns.inspect}"
        end
        unless KNOWN_COLLATIONS.include?(collation) || collation.to_s.match?(/\A[A-Za-z_][A-Za-z0-9_]*\z/)
          raise ArgumentError, "Unsupported SQLite collation #{collation.inspect}"
        end
      end

      self
    end

    # Fills collations and the partial-index predicate the caller left out by
    # reading the unique index that backs the business key. Explicit configuration
    # always wins.
    def apply_index_defaults!(index_collations, index_predicate)
      index_collations.each do |column, collation|
        @collations[column] ||= collation
      end
      @active_predicate ||= index_predicate if index_predicate.present?
      self
    end

    private

    def string_columns(value)
      Array(value).compact.map(&:to_s)
    end

    def normalize_collations(value)
      case value
      when Hash
        value.each_with_object({}) do |(column, collation), result|
          result[column.to_s] = collation.to_s.upcase
        end
      when Array
        # An array of key columns that use SQLite's ASCII NOCASE collation.
        value.each_with_object({}) { |column, result| result[column.to_s] = "NOCASE" }
      when String
        { value.to_s => "NOCASE" }
      else
        {}
      end
    end

    def quote_identifier(name)
      "\"#{name.to_s.gsub('"', '""')}\""
    end
  end

  # Drives one receipt-enabled import: an ordered in-Ruby revision fold seeded by
  # authoritative SQLite lookups, followed by normal batched multi-VALUES writes
  # through the SQLite adapter's +insert_many+ entry point with a revision-guarded
  # partial-index UPSERT and RETURNING so every written receipt gets its real
  # primary key and written revision.
  class SQLite3ReceiptEngine
    MIN_VERSION_FOR_RETURNING = "3.35.0"

    attr_reader :connection, :model, :column_names, :attributes, :values_sql,
                :insert_sql, :options, :config

    def initialize(connection, model, column_names, attributes, values_sql, insert_sql, options, receipt_option)
      @connection = connection
      @model = model
      @column_names = column_names
      @attributes = attributes
      @values_sql = values_sql
      @insert_sql = insert_sql
      @options = options
      @config = SQLite3ReceiptConfig.normalize(options, receipt_option).validate!(column_names, model.primary_key)
    end

    def call
      unless Gem::Version.new(connection.database_version) >= Gem::Version.new(MIN_VERSION_FOR_RETURNING)
        raise ArgumentError, "Receipts require SQLite #{MIN_VERSION_FOR_RETURNING} or newer (RETURNING); " \
                             "current version is #{connection.database_version}"
      end

      apply_catalog_defaults!

      pk_columns = Array(model.primary_key).map(&:to_s)
      @pk_column = pk_columns.first || column_names.first.to_s
      @revision_index = column_names.map(&:to_s).index(config.revision_column)
      @key_indexes = config.key_columns.map { |name| column_names.map(&:to_s).index(name) }

      receipts = []
      writes = []
      fold = {}
      returned_ids = []
      returned_rows = []
      statement_count = 0

      connection.transaction do
        attributes.each_with_index do |row_values, index|
          key_values = @key_indexes.map { |column_index| row_values[column_index] }
          fold_key = build_fold_key(key_values)
          incoming_revision = row_values[@revision_index]
          incoming_number = revision_number(incoming_revision)
          key_hash = config.key_columns.zip(key_values).to_h

          state = if fold.key?(fold_key)
                    fold[fold_key]
                  else
                    fold[fold_key] = lookup_active_row(key_values)
                  end

          if state.nil?
            receipt = RowReceipt.new(
              index: index, status: :inserted, key: key_hash, fold_key: fold_key,
              incoming_revision: incoming_revision, current_revision: nil,
              written_revision: incoming_revision
            )
            fold[fold_key] = { id: nil, revision: incoming_number, known: false }
            writes << { index: index, fold_key: fold_key, tuple: values_sql[index], receipt: receipt }
          elsif revision_greater?(incoming_number, state[:revision])
            receipt = RowReceipt.new(
              index: index, status: :updated, id: state[:id], key: key_hash, fold_key: fold_key,
              incoming_revision: incoming_revision, current_revision: state[:revision],
              written_revision: incoming_revision
            )
            state[:revision] = incoming_number
            writes << { index: index, fold_key: fold_key, tuple: values_sql[index], receipt: receipt }
          else
            receipt = RowReceipt.new(
              index: index, status: :skipped, id: state[:id], key: key_hash, fold_key: fold_key,
              incoming_revision: incoming_revision, current_revision: state[:revision],
              reason: :revision_not_greater
            )
          end

          receipts << receipt
        end

        statement_count = execute_writes(writes, fold, returned_ids, returned_rows)

        # A skip decided against a row created earlier in this same import has no
        # id until the insert batch's RETURNING populated the fold state.
        receipts.each { |receipt| receipt.id ||= fold[receipt.fold_key]&.dig(:id) }
      end

      ActiveRecord::Import::Result.new([], statement_count, returned_ids, returned_rows, nil, receipts)
    end

    private

    # Reads the unique (optionally partial) index backing the configured key so
    # NOCASE collations and the retirement predicate don't have to be repeated.
    def apply_catalog_defaults!
      collations = {}
      predicate = nil

      index_rows = connection.exec_query("PRAGMA index_list(#{connection.quote(model.table_name)})")
      index_rows.each do |index_row|
        index_name = index_row["name"]
        next unless index_row["unique"].to_i == 1

        info = connection.exec_query("PRAGMA index_xinfo(#{connection.quote(index_name)})")
        key_columns = info.rows.select { |row| row[5].to_i == 1 && !row[2].nil? }
                             .sort_by { |row| row[0].to_i }
                             .map { |row| row[2].to_s }
        next unless key_columns == config.key_columns

        key_columns.each do |column|
          collation = info.rows.find { |row| row[2].to_s == column && row[5].to_i == 1 }&.dig(4)
          collations[column] = collation.to_s.upcase if collation.present? && collation.to_s != "BINARY"
        end

        index_sql = connection.select_value(
          "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = #{connection.quote(index_name)}"
        )
        predicate = index_sql[/\bWHERE\s+(.+)\z/mi, 1] if index_sql
        break
      end

      config.apply_index_defaults!(collations, predicate&.strip)
    rescue ActiveRecord::StatementInvalid
      # Catalog introspection is a convenience; explicit configuration still works.
    end

    def execute_writes(writes, fold, returned_ids, returned_rows)
      batch_size = options[:batch_size].to_i
      batch_size = writes.size if batch_size <= 0

      post_sql = receipt_post_sql
      statement_count = 0

      writes.each_slice(batch_size) do |batch|
        batch_values = batch.map { |write| write[:tuple] }
        result = connection.insert_many(
          [insert_sql, post_sql].flatten,
          batch_values,
          options,
          "#{model.model_name.name} Receipts"
        )
        statement_count += result.num_inserts

        rows = Array(result.results)
        if rows.size != batch.size
          raise ReceiptVerificationError,
                "expected #{batch.size} RETURNING rows for a receipt batch but the database returned #{rows.size}"
        end

        batch.each_with_index do |write, position|
          row = rows[position]
          receipt = write[:receipt]
          returned_id = row["_ar_returned_id"]
          returned_revision = row["_ar_returned_rev"]

          if receipt.id && receipt.id != returned_id
            raise ReceiptVerificationError,
                  "receipt at input position #{receipt.position} matched primary key #{receipt.id} " \
                  "but the write returned #{returned_id}"
          end
          receipt.id = returned_id

          fold_state = fold[write[:fold_key]]
          fold_state[:id] = returned_id if fold_state && fold_state[:id].nil?

          unless revisions_equal?(returned_revision, receipt.written_revision)
            raise ReceiptVerificationError,
                  "receipt at input position #{receipt.position} wrote revision #{receipt.written_revision.inspect} " \
                  "but RETURNING reports #{returned_revision.inspect}"
          end

          returned_ids << returned_id
          returned_rows << row
        end
      end

      statement_count
    end

    def receipt_post_sql
      target = "(#{config.key_columns.map { |column| key_column_sql(column) }.join(', ')})"
      sql = +" ON CONFLICT #{target} "
      sql << "WHERE #{config.active_predicate} " if config.active_predicate.present?

      set_clause = config.update_columns.map do |column|
        quoted = connection.quote_column_name(column)
        "#{quoted}=EXCLUDED.#{quoted}"
      end.join(',')
      sql << "DO UPDATE SET #{set_clause} "
      sql << "WHERE EXCLUDED.#{connection.quote_column_name(config.revision_column)} > " \
             "#{model.quoted_table_name}.#{connection.quote_column_name(config.revision_column)} "
      sql << "RETURNING #{connection.quote_column_name(@pk_column)} AS _ar_returned_id, " \
             "#{connection.quote_column_name(config.revision_column)} AS _ar_returned_rev"
      sql.freeze
    end

    def key_column_sql(column)
      quoted = connection.quote_column_name(column)
      collation = config.collations[column]
      collation ? "#{quoted} COLLATE #{collation}" : quoted
    end

    def lookup_active_row(key_values)
      conditions = config.key_columns.zip(key_values).map do |column, value|
        "#{key_column_sql(column)} = #{connection.quote(value)}"
      end.join(' AND ')

      sql = +"SELECT #{connection.quote_column_name(@pk_column)} AS _ar_pk, " \
            "#{connection.quote_column_name(config.revision_column)} AS _ar_rev " \
            "FROM #{model.quoted_table_name} WHERE #{conditions}"
      sql << " AND (#{config.active_predicate})" if config.active_predicate.present?
      sql << " LIMIT 1"

      row = connection.exec_query(sql).to_a.first
      return nil unless row

      { id: row["_ar_pk"], revision: revision_number(row["_ar_rev"]), known: true }
    end

    # SQLite's NOCASE collation only folds ASCII A-Z, so the Ruby fold key uses
    # the same ASCII-only folding for key columns declared NOCASE.
    def build_fold_key(key_values)
      config.key_columns.zip(key_values).map do |column, value|
        text = value.nil? ? "\0" : value.to_s
        if config.collations[column] == 'NOCASE'
          text.tr('A-Z', 'a-z')
        else
          text
        end
      end.join("\u001F")
    end

    def revision_number(value)
      return nil if value.nil?
      Integer(value)
    rescue ArgumentError, TypeError
      value
    end

    def revision_greater?(incoming, current)
      return false if incoming.nil? || current.nil?
      if incoming.is_a?(Integer) && current.is_a?(Integer)
        incoming > current
      else
        begin
          Integer(incoming) > Integer(current)
        rescue ArgumentError, TypeError
          incoming.to_s > current.to_s
        end
      end
    end

    def revisions_equal?(database_value, receipt_value)
      revision_number(database_value) == revision_number(receipt_value) ||
        database_value == receipt_value
    end
  end
end
