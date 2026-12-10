require "digest"
require "json"
require "securerandom"
require "time"

module PgSync
  # Row-count batches backed by a destination-side work-order ledger.
  #
  # First use of a work order freezes the approved source rows (after shared
  # column selection and group filtering) into the destination. Every retry
  # reads that frozen snapshot, never the live source, so an approval never
  # absorbs later source edits. Each batch commits business rows, its row
  # ranges, its receipt entry, and row-version guards in one transaction.
  #
  # A work order may cover several streams (tables/groups), each with its own
  # filter, shared columns, and store partition. There is exactly one business
  # receipt per work order; it is extended, never re-created, as batches land.
  class WorkOrderSync
    class AlreadyCommitted < StandardError; end

    include Utils
    include WorkOrderPlanner

    BATCH_COLUMNS = %w[pgsync_row_no pgsync_partition pgsync_key_json pgsync_batch_no].freeze
    RESERVED_PREFIX = "pgsync_"

    attr_reader :task, :opts, :source, :destination, :table

    def initialize(task:, opts:)
      @task = task
      @opts = opts
      @source = task.source
      @destination = task.destination
      @table = task.table
    end

    def perform
      initialize_definition
      validate_task!
      @work_order_id = resolved_work_order_id

      @receipt_id = WorkOrderPlanner.receipt_id(@work_order_id)

      ledger.ensure_schema
      @work_order = ensure_work_order
      ledger.create_receipt(@work_order_id, @receipt_id)

      # A new approval has nothing committed yet. Its receipt must say so
      # before any batch runs, including a run that dies before the first batch.
      ledger.refresh_receipt(@work_order_id, @receipt_id)

      notice_source_change

      result = run_batches
      @work_order = ledger.work_order(@work_order_id, @stream_id)
      status = ledger.refresh_stream_status(@work_order)
      ledger.refresh_receipt(@work_order_id, @receipt_id)
      log_receipt(status, result)
      if result[:failures].any?
        labels = result[:failures].map { |failure| "#{failure[:partition]}/#{failure[:batch_no]}" }
        return result.merge(receipt_id: ledger.receipt_id(@work_order_id), status: "error",
                           message: "#{labels.size} batch(es) not committed: #{labels.join(", ")}")
      end

      receipt = ledger.receipt(@work_order_id)
      receipt_status = receipt && receipt["complete"] ? "complete" : "partial"
      pending_stores = result[:pending_batches].map { |b| b["partition"].to_s }.uniq

      result.merge(receipt_id: ledger.receipt_id(@work_order_id), status: "success",
                   receipt_status: receipt_status,
                   pending_stores: pending_stores)
    end

    private

    def initialize_definition
      @batch_rows = (opts[:batch_rows] || opts[:batch_size] || default_batch_rows).to_i
      @batch_rows_explicit = !opts[:batch_rows].nil?
      raise Error, "Batch size must be greater than zero" unless @batch_rows > 0
      # Row-count batches are the resumable form of --in-batches; accepting the
      # old flag keeps existing invocations working while adding the ledger.

      @filter_sql = WorkOrderPlanner.normalize_filter(task.sql_clause)
      @definition = {
        source_table: table.full_name,
        target_table: table.full_name,
        partition_key: primary_key.first,
        batch_rows: @batch_rows,
        columns: task.shared_fields,
        filter_sql: @filter_sql
      }
      stream_name_opt = (opts[:stream] || opts[:cabinet]).to_s.strip
      @stream_name = stream_name_opt.empty? ? default_stream_name : stream_name_opt
      @stream_id = stream_id_for(@stream_name, @definition)
    end

    def validate_task!
      raise Error, "Cannot use --truncate with row batches" if opts[:truncate]
      raise Error, "Cannot use --overwrite with row batches" if opts[:overwrite]
      raise Error, "Primary key required for row batches" if primary_key.empty?
      if task.to_primary_key.empty?
        raise Error, "Primary key required for row batches"
      end
      unless primary_key == task.to_primary_key
        raise Error, "Source and destination primary keys must match for row batches: #{primary_key.join(", ")} vs #{task.to_primary_key.join(", ")}"
      end
      unless (primary_key - task.shared_fields).empty?
        raise Error, "Primary key columns must be shared with the destination for row batches"
      end

      reserved = task.shared_fields.select { |field| field.start_with?(RESERVED_PREFIX) }
      if reserved.any?
        raise Error, "Shared columns use the reserved pgsync_ prefix: #{reserved.join(", ")}"
      end
    end

    def ledger
      @ledger ||= WorkOrderLedger.new(destination)
    end

    # Ordering, partitioning, and batch keys come from the frozen source
    # primary key, not the target's: the approval is about source rows.
    def primary_key
      @primary_key ||= task.from_primary_key.empty? ? task.to_primary_key : task.from_primary_key
    end

    # An explicit id is the normal way to resume an approval. Without one,
    # derive a stable id from the table, normalized filter, and shared columns:
    # the same call resumes the same frozen source version, while a changed
    # filter naturally starts a new approval instead of mixing versions.
    def resolved_work_order_id
      explicit = opts[:work_order].to_s.strip
      return explicit unless explicit.empty?

      payload = [table.full_name, @filter_sql, @definition[:columns].join(",")].join("\0")
      "auto-#{Digest::SHA256.hexdigest(payload)[0, 16]}"
    end

    def default_batch_rows
      10_000
    end

    # The filter is part of the stream identity. A later filter change is then
    # a different stream, which the target-table rule below refuses inside an
    # existing work order instead of silently mixing source versions.
    def default_stream_name
      parts = [table.full_name]
      parts << @filter_sql unless @filter_sql.empty?
      parts.join(" ")
    end

    def stream_id_for(name, definition)
      payload = [
        name,
        definition[:source_table],
        definition[:target_table],
        definition[:partition_key],
        definition[:columns].join(",")
      ].join("\0")
      Digest::SHA256.hexdigest(payload)[0, 20]
    end

    def ensure_work_order
      lock_name = "pgsync_wo_#{@work_order_id}_#{@stream_name}"
      destination.execute("SELECT pg_advisory_lock(hashtext(#{escape(lock_name)}))")
      begin
        existing = ledger.work_order(@work_order_id, @stream_id)
        named = ledger.work_order_by_name(@work_order_id, @stream_name)
        if existing
          validate_work_order(existing)
        elsif named
          if named["stream_id"] == @stream_id
            validate_work_order(named)
          else
            raise Error, "Work order #{@work_order_id} already has a stream named #{@stream_name.inspect} with a different filter or column list. Use a new work order for a changed source version."
          end
        else
          # A single work order may contain several streams for the same
          # target table (different groups with different filters or shared
          # columns). Each stream has its own frozen snapshot and identity, so
          # they stay separately auditable under one work-order receipt.
          approve_work_order
        end
      ensure
        destination.execute("SELECT pg_advisory_unlock(hashtext(#{escape(lock_name)}))")
      end
    end

    def validate_work_order(work_order)
      stored_batch_rows = work_order["batch_rows"].to_i
      if stored_batch_rows != @batch_rows && @batch_rows_explicit &&
          ledger.done_batches(@work_order_id, work_order["stream_id"]).empty?
        reschedule_batches(work_order, stored_batch_rows, @batch_rows)
        work_order = ledger.work_order(@work_order_id, work_order["stream_id"])
      end

      if work_order["stream_id"] != @stream_id
        raise Error, "Work order #{@work_order_id} already has a stream named #{@stream_name.inspect} with a different filter, column list, or primary key. Use a new work order for a changed source version."
      end

      stored_filter = work_order["filter_sql"].to_s.strip
      stored_columns = JSON.parse(work_order["columns_json"])
      stored = {
        source_table: work_order["source_table"],
        target_table: work_order["target_table"],
        partition_key: work_order["partition_key"],
        columns: stored_columns,
        filter_sql: stored_filter
      }

      if stored[:filter_sql] != @filter_sql ||
          stored[:columns] != @definition[:columns] ||
          stored[:partition_key] != @definition[:partition_key] ||
          stored[:source_table] != @definition[:source_table] ||
          stored[:target_table] != @definition[:target_table]
        raise Error, "Work order #{@work_order_id} stream #{@stream_name} was approved with a different filter, columns, or primary key. Use a new work order for a new source version."
      end

      stored_batch_rows = work_order["batch_rows"].to_i
      if stored_batch_rows != @batch_rows
        if @batch_rows_explicit
          raise Error, "Work order #{@work_order_id} stream #{@stream_name} already has committed batches at size #{stored_batch_rows}; use a new work order to change --batch-rows"
        else
          # Resume without an explicit size adopts the approved size, so the
          # frozen batch numbers remain authoritative.
          @batch_rows = stored_batch_rows
          @definition[:batch_rows] = @batch_rows
          @stream_id = stream_id_for(@stream_name, @definition)
          work_order = ledger.work_order(@work_order_id, @stream_id) || work_order
        end
      end

      snapshot_columns = destination.execute(<<~SQL, [work_order["snapshot_table"]]).to_a
        SELECT column_name FROM information_schema.columns
        WHERE table_schema || '.' || table_name = $1
        ORDER BY ordinal_position
      SQL
      expected = (@definition[:columns] + BATCH_COLUMNS)
      actual = snapshot_columns.map { |row| row["column_name"] }
      missing = expected - actual
      if missing.any?
        raise Error, "Approved source snapshot for work order #{@work_order_id} (#{@stream_name}) is missing #{missing.join(", ")}"
      end

      missing_target_columns = @definition[:columns] - task.to_fields
      if missing_target_columns.any?
        raise Error, "Work order #{@work_order_id} stream #{@stream_name} approved columns missing from the destination: #{missing_target_columns.join(", ")}"
      end

      unless ledger.snapshot_exists?(work_order["snapshot_table"])
        raise Error, "Approved source snapshot is missing for work order #{@work_order_id} (#{@stream_name}); refusing to read the live source again"
      end

      snapshot_rows = destination.execute("SELECT COUNT(*) AS count FROM #{ledger.quote_qualified(work_order['snapshot_table'])}").first["count"].to_i
      if snapshot_rows != work_order["approved_rows"].to_i
        raise Error, "Approved source snapshot for work order #{@work_order_id} (#{@stream_name}) has #{snapshot_rows} rows, expected #{work_order['approved_rows']}; refusing to resume from a damaged snapshot"
      end

      work_order
    end

    def reschedule_batches(work_order, old_size, new_size)
      snapshot = work_order["snapshot_table"]
      destination.transaction do
        ledger.renumber_snapshot(snapshot, new_size)
        total = ledger.plan("snapshot_table" => snapshot).size
        ledger.update_batch_rows(@work_order_id, @stream_id, new_size)
        ledger.update_batch_total(@work_order_id, @stream_id, total)
      end
      destination.execute(<<~SQL, [@work_order_id, "batch size changed from #{old_size} to #{new_size} before any batch committed"])
        INSERT INTO #{quote_ident(WorkOrderLedger::SCHEMA)}.work_order_attempts
          (work_order_id, stream_id, "partition", batch_no, status, error, started_at, finished_at)
        VALUES ($1, 'reschedule', '', 0, 'info', $2, now(), now())
      SQL
    end

    def approved_source_filter
      WorkOrderPlanner.filter_clause(@filter_sql)
    end

    # Freeze the approved source version in the destination. The copy applies
    # the existing data-rule projection exactly once; later retries consume the
    # stored values and therefore cannot be affected by random rules or source
    # updates.
    def approve_work_order
      version_no = ledger.work_order_version(@work_order_id) || ledger.next_version
      base = Digest::SHA256.hexdigest("#{@work_order_id}\0#{@stream_id}")[0, 20]
      final_name = "wo_#{base}_s#{@stream_id[0, 12]}"
      final_table = "#{WorkOrderLedger::SCHEMA}.#{final_name}"
      temp_name = "#{WorkOrderLedger::SCHEMA}.tmp_#{final_name}_#{SecureRandom.hex(4)}"

      ledger.drop_snapshot(temp_name)
      create_snapshot_table(temp_name)
      begin
        count, source_digest, snapshot_digest = fill_snapshot(temp_table: temp_name)

        ledger.drop_snapshot(final_table)
        destination.execute("ALTER TABLE #{ledger.quote_qualified(temp_name)} RENAME TO #{quote_ident(final_name)}")
        batch_total = approved_batch_total(final_table, count)

        attributes = @definition.merge(
          work_order_id: @work_order_id,
          stream_id: @stream_id,
          stream_name: @stream_name,
          source_digest: source_digest,
          snapshot_digest: snapshot_digest,
          approved_rows: count,
          batch_total: batch_total,
          snapshot_table: final_table,
          version_no: version_no
        )

        destination.transaction do
          destination.execute("SELECT pg_advisory_xact_lock(hashtext(#{escape("pgsync_wo_version_#{@work_order_id}")}))")
          # A stream approved concurrently may already have chosen the shared
          # version; reuse it so sibling streams cannot supersede each other.
          shared = ledger.work_order_version(@work_order_id)
          attributes[:version_no] = shared if shared && shared != version_no
          ledger.insert_work_order(attributes)
        end

        ledger.work_order(@work_order_id, @stream_id)
      rescue
        ledger.drop_snapshot(temp_name)
        ledger.drop_snapshot(final_table)
        raise
      end
    end

    def create_snapshot_table(name)
      columns = @definition[:columns].map { |field| quote_ident(field) }.join(", ")
      destination.execute(<<~SQL)
        CREATE TABLE #{ledger.quote_qualified(name)} AS
        SELECT #{columns} FROM #{quote_ident_full(table)} WITH NO DATA
      SQL
      destination.execute("ALTER TABLE #{ledger.quote_qualified(name)} ADD COLUMN pgsync_row_no bigint NOT NULL DEFAULT 0")
      destination.execute("ALTER TABLE #{ledger.quote_qualified(name)} ADD COLUMN pgsync_partition text")
      destination.execute("ALTER TABLE #{ledger.quote_qualified(name)} ADD COLUMN pgsync_key_json text")
      destination.execute("ALTER TABLE #{ledger.quote_qualified(name)} ADD COLUMN pgsync_batch_no integer")
    end

    def fill_snapshot(temp_table:)
      key_fields = primary_key
      order = key_fields.map { |field| quote_ident(field) }.join(", ")
      partition_expr = "#{quote_ident(key_fields.first)}::text"
      key_expr = "json_build_array(#{key_fields.map { |field| "#{quote_ident(field)}::text" }.join(", ")})::text"

      projected = task.copy_fields
      # Batch membership is decided once, at approval, from the full
      # primary-key order. It never crosses a store boundary, and every
      # approved row belongs to exactly one batch.
      inner = <<~SQL
        SELECT
          ROW_NUMBER() OVER (ORDER BY #{order}) AS pgsync_row_no,
          #{partition_expr} AS pgsync_partition,
          #{key_expr} AS pgsync_key_json,
          ((ROW_NUMBER() OVER (PARTITION BY #{partition_expr} ORDER BY #{order}) - 1) / #{@batch_rows})::integer AS pgsync_batch_no,
          #{projected}
        FROM #{quote_ident_full(table)}#{approved_source_filter}
      SQL
      select_sql = <<~SQL
        SELECT pgsync_row_no, pgsync_partition, pgsync_key_json, pgsync_batch_no,
               #{@definition[:columns].map { |field| quote_ident(field) }.join(", ")}
        FROM (#{inner}) pgsync_approved
        ORDER BY pgsync_row_no
      SQL

      dest_fields = (BATCH_COLUMNS + @definition[:columns]).map { |field| quote_ident(field) }.join(", ")
      dest_sql = "COPY #{ledger.quote_qualified(temp_table)} (#{dest_fields}) FROM STDIN"
      count_sql = "SELECT COUNT(*) AS count FROM #{quote_ident_full(table)}#{approved_source_filter}"

      source.log_sql(select_sql)
      source.log_sql(count_sql)
      destination.log_sql(dest_sql)

      result = nil

      # A repeatable read keeps the count, the raw-source fingerprint, and the
      # frozen copy on one version of the source table.
      source.transaction(isolation: "REPEATABLE READ") do
        source_digest = live_source_digest
        approved_count = source.execute(count_sql).first["count"].to_i

        if approved_count == 0
          # No eligible rows: do not open an empty COPY.
          result = [0, source_digest, WorkOrderPlanner.digest_lines([])]
        else
          digest = Digest::SHA256.new
          count = 0
          destination.conn.copy_data(dest_sql) do
            source.conn.copy_data(select_sql) do
              while (row = source.conn.get_copy_data)
                digest.update(row)
                digest.update("\n")
                destination.conn.put_copy_data(row)
                count += 1
              end
            end
          end
          if count != approved_count
            raise Error, "Approved source changed while freezing work order #{@work_order_id} (#{@stream_name}); expected #{approved_count} rows but copied #{count}. Retry the approval."
          end
          result = [count, source_digest, digest.hexdigest]
        end
      end

      result
    end

    # Freeze the approved batch count as part of approval. Later resumes read
    # this number rather than recomputing it from rows visible at that time.
    def approved_batch_total(snapshot_table, count)
      return 0 if count == 0
      ledger.plan("snapshot_table" => snapshot_table).size
    end

    # Fingerprint the raw source rows under the approved filter. This is what
    # later runs compare against to report that the live source changed.
    def live_source_digest
      key_fields = primary_key
      order = key_fields.map { |field| quote_ident(field) }.join(", ")
      columns = (key_fields + (task.from_fields - key_fields)).uniq
      selected = columns.map { |field| quote_ident(field) }.join(", ")
      sql = <<~SQL
        SELECT COALESCE(md5(string_agg(pgsync_row::text, E'\\n' ORDER BY #{order})), md5('')) AS digest
        FROM (
          SELECT #{selected} FROM #{quote_ident_full(table)}#{approved_source_filter}
        ) pgsync_row
      SQL
      source.execute(sql).first["digest"]
    end

    def notice_source_change
      current = live_source_digest
      destination.execute(<<~SQL, [@work_order_id, @stream_id, current])
        UPDATE #{quote_ident(WorkOrderLedger::SCHEMA)}.work_orders
        SET last_observed_digest = $3,
            last_checked_at = now(),
            source_changed_at = CASE
              WHEN source_digest <> $3 THEN COALESCE(source_changed_at, now())
              ELSE source_changed_at
            END
        WHERE work_order_id = $1 AND stream_id = $2
      SQL

      if @work_order["source_digest"] && current != @work_order["source_digest"]
        warning "Work order #{@work_order_id} (#{@stream_name}): source changed after approval; resuming from the approved source version"
      end
    end

    def selected_stores
      @selected_stores ||= WorkOrderPlanner.parse_stores(opts[:stores])
    end

    def run_batches
      full_plan = ledger.plan(@work_order)

      unless selected_stores.empty?
        known = full_plan.map { |batch| batch["partition"].to_s }
        missing = selected_stores - known
        missing.each do |store|
          warning "    Work order #{@work_order_id} #{@stream_name}: store #{store} has no approved rows in this stream"
        end
      end

      plan = full_plan.select { |batch| selected_stores.empty? || selected_stores.include?(batch["partition"].to_s) }
      done = ledger.done_batches(@work_order_id, @stream_id).to_h do |batch|
        [[batch["partition"].to_s, batch["batch_no"].to_i], batch]
      end

      failures = []
      skipped = []
      pending = []
      executed = 0
      failed = false

      plan.each do |batch|
        partition = batch["partition"].to_s
        batch_no = batch["batch_no"].to_i

        # Re-check the committed state right before touching the batch. A
        # concurrent resume may have committed it since the preflight read.
        if done.key?([partition, batch_no]) || ledger.batch_done?(@work_order_id, @stream_id, partition, batch_no)
          skipped << batch
          next
        end

        if failed && opts[:fail_fast]
          # Stop here; the remaining batches are reported as pending below.
          break
        end

        begin
          apply_batch(batch)
          executed += 1
        rescue AlreadyCommitted
          skipped << batch
        rescue => e
          failed = true
          failures << {partition: partition, batch_no: batch_no, message: e.message}
          warning "    Work order #{@work_order_id} #{@stream_name}: batch #{partition}/#{batch_no} failed (#{e.message})"
        end
      end

      not_committed = full_plan.reject do |batch|
        done.key?([batch["partition"].to_s, batch["batch_no"].to_i]) ||
          ledger.batch_done?(@work_order_id, @stream_id, batch["partition"].to_s, batch["batch_no"].to_i)
      end
      pending = (pending + not_committed).uniq { |batch| [batch["partition"].to_s, batch["batch_no"].to_i] }

      {
        status: failures.empty? ? "success" : "error",
        batches: plan,
        failures: failures,
        skipped: skipped,
        executed: executed,
        skipped_count: skipped.size,
        pending_batches: pending,
        complete: pending.empty?
      }
    end

    def apply_batch(batch)
      partition = batch["partition"].to_s
      batch_no = batch["batch_no"].to_i
      attempt_id = ledger.record_attempt_started(@work_order_id, @stream_id, partition, batch_no)

      begin
        destination.transaction do
          # Locking the target (table, store) first serializes only batches
          # that could contend for the same keys.
          guard_target_table(partition)
          reserve_batch(partition, batch_no)
          written, superseded = write_batch(partition, batch_no)
          record_row_versions(partition, batch_no)
          digest = batch_digest(partition, batch_no)
          ledger.record_batch(
            work_order_id: @work_order_id,
            stream_id: @stream_id,
            partition: partition,
            batch_no: batch_no,
            first_row_no: batch["first_row_no"],
            last_row_no: batch["last_row_no"],
            first_key: batch["first_key"],
            last_key: batch["last_key"],
            row_count: batch["row_count"].to_i,
            written_count: written,
            superseded_count: superseded,
            commit_id: batch_commit_id(partition, batch_no),
            digest: digest
          )
          # Restore the receipt in the same transaction as the write, so a
          # committed batch always has its business receipt.
          ledger.refresh_receipt(@work_order_id, @receipt_id)
          ledger.refresh_stream_status(@work_order)
          ledger.finish_attempt(attempt_id, "done")
        end
      rescue AlreadyCommitted
        ledger.finish_attempt(attempt_id, "skipped", "batch already committed")
        raise
      rescue
        # The attempt row lives outside the rolled-back batch transaction so a
        # crash or failure remains visible in the work-order audit. Do not let
        # an audit-write failure hide the original batch error.
        error = $!.message
        begin
          destination.execute(<<~SQL, [attempt_id, error])
            UPDATE #{quote_ident(WorkOrderLedger::SCHEMA)}.work_order_attempts
            SET status = 'failed', error = $2, finished_at = now()
            WHERE id = $1
          SQL
        rescue
        end
        raise
      end

      log_batch(batch)
    end

    # Claim the batch row before doing any business work. A concurrent run that
    # committed the same batch first leaves a 'done' row, and its unique key
    # makes this insert fail so the attempt rolls back without rewriting rows.
    def reserve_batch(partition, batch_no)
      ledger.reset_pending_batch(@work_order_id, @stream_id, partition, batch_no)
      destination.execute(<<~SQL)
        INSERT INTO #{quote_ident(WorkOrderLedger::SCHEMA)}.work_order_batches
          (work_order_id, stream_id, "partition", batch_no, first_row_no, last_row_no,
           first_key, last_key, row_count, written_count, superseded_count, commit_id,
           digest, status, committed_at)
        VALUES
          (#{escape(@work_order_id)}, #{escape(@stream_id)}, #{escape(partition)}, #{batch_no.to_i},
           0, 0, '', '', 0, 0, 0, #{escape(batch_commit_id(partition, batch_no))}, '', 'pending', now())
      SQL
    rescue PG::UniqueViolation
      raise AlreadyCommitted
    end

    # Serializes batch commits that target the same table so the row-version
    # guard is authoritative even when a new version of a work order runs
    # while an older one is still catching up.
    def guard_target_table(partition)
      # Batches for different stores touch disjoint keys, so lock per
      # (table, store) to keep parallel store transfers parallel.
      key = "pgsync_target_#{table.full_name}_#{partition}"
      destination.execute("SELECT pg_advisory_xact_lock(hashtext(#{escape(key)}))")
    end

    def write_batch(partition, batch_no)
      fields = task.fields
      conflict = primary_key.map { |field| quote_ident(field) }.join(", ")
      # Batch mode never truncates or deletes; it upserts shared columns only.
      action =
        if opts[:preserve]
          "NOTHING"
        else
          setter = task.shared_fields.reject { |field| primary_key.include?(field) }
            .map { |field| "#{quote_ident(field)} = EXCLUDED.#{quote_ident(field)}" }
          setter.any? ? "UPDATE SET #{setter.join(", ")}" : "NOTHING"
        end

      sql = <<~SQL
        INSERT INTO #{quote_ident_full(table)} (#{fields})
        SELECT #{fields}
        FROM (#{writable_batch_select(partition, batch_no)}) pgsync_batch
        ON CONFLICT (#{conflict}) DO #{action}
      SQL
      destination.log_sql(sql)
      total = batch_row_count(partition, batch_no)

      # Report what actually happened to the target: rows updated or inserted
      # by this batch are written; the rest were superseded or preserved.
      affected = destination.conn.exec(sql).cmd_tuples
      [affected, total - affected]
    end

    def record_row_versions(partition, batch_no)
      version_no = @work_order["version_no"].to_i
      sql = <<~SQL
        INSERT INTO #{quote_ident(WorkOrderLedger::SCHEMA)}.row_versions
          (target_table, key_json, work_order_id, version_no, updated_at)
        SELECT #{escape(table.full_name)}, pgsync_key_json, #{escape(@work_order_id)}, #{version_no}, now()
        FROM (#{writable_batch_select(partition, batch_no)}) pgsync_batch
        ON CONFLICT (target_table, key_json) DO UPDATE SET
          work_order_id = EXCLUDED.work_order_id,
          version_no = EXCLUDED.version_no,
          updated_at = EXCLUDED.updated_at
      SQL
      destination.log_sql(sql)
      destination.conn.exec(sql)
    end

    # Rows whose key already carries a newer work-order version are counted as
    # superseded: they remain in the batch range but are not written again.
    def writable_batch_select(partition, batch_no)
      version_no = @work_order["version_no"].to_i
      <<~SQL
        SELECT pgsync_batch.*
        FROM (#{batch_select(partition, batch_no)}) pgsync_batch
        WHERE NOT EXISTS (
          SELECT 1
          FROM #{quote_ident(WorkOrderLedger::SCHEMA)}.row_versions rv
          WHERE rv.target_table = #{escape(table.full_name)}
            AND rv.key_json = pgsync_batch.pgsync_key_json
            AND rv.version_no > #{version_no}
        )
      SQL
    end

    def batch_row_count(partition, batch_no)
      sql = "SELECT COUNT(*) AS count FROM (#{batch_select(partition, batch_no)}) pgsync_batch"
      destination.execute(sql).first["count"].to_i
    end

    def batch_select(partition, batch_no)
      <<~SQL
        SELECT pgsync_batch.*
        FROM (
          SELECT pgsync_source.*
          FROM #{ledger.quote_qualified(@work_order["snapshot_table"])} pgsync_source
          WHERE pgsync_partition = #{escape(partition)}
        ) pgsync_batch
        WHERE pgsync_batch_no = #{batch_no.to_i}
        ORDER BY pgsync_row_no
      SQL
    end

    def batch_digest(partition, batch_no)
      text_expr = @definition[:columns].map do |field|
        "COALESCE(#{quote_ident(field)}::text, '')"
      end.join(" || '|' || ")
      sql = <<~SQL
        SELECT COALESCE(md5(string_agg(pgsync_key_json || ':' || #{text_expr}, E'\\n' ORDER BY pgsync_row_no)), md5('')) AS digest
        FROM (#{batch_select(partition, batch_no)}) pgsync_batch
      SQL
      destination.execute(sql).first["digest"]
    end

    # Internal commit id for a batch; the single business receipt is the
    # work-order-level receipt created above.
    def batch_commit_id(partition, batch_no)
      "BATCH-#{Digest::SHA256.hexdigest("#{@work_order_id}\0#{@stream_id}\0#{partition}\0#{batch_no}")[0, 24]}"
    end

    def log_batch(batch)
      commit = batch_commit_id(batch["partition"].to_s, batch["batch_no"].to_i)
      log "    Work order #{@work_order_id} #{@stream_name}: batch #{batch['partition']}/#{batch['batch_no']} rows #{batch['first_key']}..#{batch['last_key']} count=#{batch['row_count']} commit=#{commit}"
      keys = batch_keys(batch["partition"].to_s, batch["batch_no"].to_i)
      log "      keys=#{JSON.generate(keys)}" if keys.any?
    end

    def batch_keys(partition, batch_no)
      return [] if batch_row_count(partition, batch_no) > 100
      sql = "SELECT pgsync_key_json FROM (#{batch_select(partition, batch_no)}) pgsync_batch ORDER BY pgsync_row_no"
      destination.execute(sql).map { |row| JSON.parse(row["pgsync_key_json"]) }
    end

    def log_receipt(status, result)
      receipt = ledger.receipt(@work_order_id)
      return unless receipt

      log "    Work order #{@work_order_id}: status=#{receipt['status']} approved=#{receipt['approved_rows']} written=#{receipt['written_rows']} batches=#{receipt['written_batches']}/#{receipt['total_batches']} receipt=#{receipt['receipt_id']}"
      if result[:pending_batches] && result[:pending_batches].any?
        stores = result[:pending_batches].map { |batch| batch["partition"].to_s }.uniq
        log "    Work order #{@work_order_id}: receipt #{receipt['receipt_id']} pending for store(s) #{stores.join(", ")}"
      elsif receipt["complete"]
        log "    Work order #{@work_order_id}: receipt #{receipt['receipt_id']} is complete"
      end
    end
  end

  # Read-only audit for a work order. Reports the approved source version(s),
  # the exact written scope, and the single business receipt.
  class WorkOrderAudit
    include Utils

    def initialize(destination)
      @destination = destination
    end

    def perform(work_order_id)
      unless ledger_schema?
        raise Error, "No work orders recorded in this destination"
      end

      ledger = WorkOrderLedger.new(@destination)
      streams = ledger.work_orders(work_order_id)
      raise Error, "Work order not found: #{work_order_id}" if streams.empty?

      receipt = ledger.receipt(work_order_id)
      {
        work_order_id: work_order_id,
        receipt: receipt && {
          receipt_id: receipt["receipt_id"],
          status: receipt["status"],
          complete: receipt["complete"],
          approved_rows: receipt["approved_rows"].to_i,
          written_rows: receipt["written_rows"].to_i,
          written_batches: receipt["written_batches"].to_i,
          total_batches: receipt["total_batches"].to_i,
          first_row_no: receipt["first_row_no"].to_i,
          last_row_no: receipt["last_row_no"].to_i,
          first_key: receipt["first_key"],
          last_key: receipt["last_key"],
          scope: JSON.parse(receipt["scope_json"] || "[]")
        },
        approved_sources: streams.map do |stream|
          {
            stream: stream["stream_name"],
            stream_id: stream["stream_id"],
            source_table: stream["source_table"],
            target_table: stream["target_table"],
            filter: stream["filter_sql"],
            columns: JSON.parse(stream["columns_json"]),
            partition_key: stream["partition_key"],
            batch_rows: stream["batch_rows"].to_i,
            version_no: stream["version_no"].to_i,
            source_digest: stream["source_digest"],
            snapshot_digest: stream["snapshot_digest"],
            snapshot_table: stream["snapshot_table"],
            approved_rows: stream["approved_rows"].to_i,
            approved_at: format_time(stream["approved_at"]),
            status: stream["status"],
            source_changed_at: format_time(stream["source_changed_at"])
          }
        end,
        written_by_store: written_by_store(work_order_id),
        attempts: attempts(work_order_id)
      }
    end

    private

    def ledger_schema?
      @destination.execute(<<~SQL).any?
        SELECT 1 FROM information_schema.schemata WHERE schema_name = '#{WorkOrderLedger::SCHEMA}'
      SQL
    end

    def written_by_store(work_order_id)
      ledger = WorkOrderLedger.new(@destination)
      ledger.written_rows_summary(work_order_id).map do |row|
        {
          stream_id: row["stream_id"],
          partition: row["partition"],
          written_rows: row["written_rows"].to_i,
          superseded_rows: row["superseded_rows"].to_i
        }
      end
    end

    # pg returns timestamptz as text here, but other callers may hand back
    # Time objects; report either consistently.
    def format_time(value)
      return nil if value.nil?
      return value if value.is_a?(String)
      value.respond_to?(:iso8601) ? value.iso8601 : value.to_s
    end

    def attempts(work_order_id)
      rows = @destination.execute(<<~SQL, [work_order_id])
        SELECT stream_id, "partition", batch_no, status, error, started_at, finished_at
        FROM #{quote_ident(WorkOrderLedger::SCHEMA)}.work_order_attempts
        WHERE work_order_id = $1
        ORDER BY id
      SQL
      rows.map do |row|
        {
          stream_id: row["stream_id"],
          partition: row["partition"],
          batch_no: row["batch_no"].to_i,
          status: row["status"],
          error: row["error"],
          started_at: format_time(row["started_at"]),
          finished_at: format_time(row["finished_at"])
        }
      end
    end
  end
end
