require "json"

module PgSync
  # Destination-side ledger for approved work orders.
  #
  # A work order is the unit of approval and of the single business receipt.
  # It may contain several streams (tables/groups), each with its own filter,
  # shared column list, batch size, and frozen source snapshot.
  class WorkOrderLedger
    include Utils

    SCHEMA = "pgsync_internal"

    attr_reader :destination

    def initialize(destination)
      @destination = destination
    end

    def ensure_schema
      destination.transaction do
        destination.execute("SELECT pg_advisory_xact_lock(hashtext('pgsync_internal_schema'))")
        destination.execute("CREATE SCHEMA IF NOT EXISTS #{quote_ident(SCHEMA)}")
        destination.execute(<<~SQL)
          CREATE TABLE IF NOT EXISTS #{quote_ident(SCHEMA)}.work_orders (
            work_order_id text NOT NULL,
            stream_id text NOT NULL,
            stream_name text NOT NULL,
            source_table text NOT NULL,
            target_table text NOT NULL,
            filter_sql text NOT NULL DEFAULT '',
            columns_json text NOT NULL,
            partition_key text NOT NULL,
            batch_rows integer NOT NULL,
            source_digest text NOT NULL,
            snapshot_digest text NOT NULL,
            approved_rows bigint NOT NULL,
            batch_total integer NOT NULL DEFAULT 0,
            approved_at timestamptz NOT NULL,
            snapshot_table text NOT NULL,
            version_no bigint NOT NULL,
            status text NOT NULL DEFAULT 'approved',
            completed_at timestamptz,
            last_observed_digest text,
            last_checked_at timestamptz,
            source_changed_at timestamptz,
            PRIMARY KEY (work_order_id, stream_id)
          )
        SQL
        destination.execute(<<~SQL)
          CREATE TABLE IF NOT EXISTS #{quote_ident(SCHEMA)}.work_order_batches (
            work_order_id text NOT NULL,
            stream_id text NOT NULL,
            "partition" text NOT NULL,
            batch_no integer NOT NULL,
            first_row_no bigint NOT NULL,
            last_row_no bigint NOT NULL,
            first_key text NOT NULL,
            last_key text NOT NULL,
            row_count integer NOT NULL,
            written_count integer NOT NULL,
            superseded_count integer NOT NULL DEFAULT 0,
            commit_id text NOT NULL,
            digest text NOT NULL,
            status text NOT NULL,
            committed_at timestamptz NOT NULL,
            PRIMARY KEY (work_order_id, stream_id, "partition", batch_no)
          )
        SQL
        destination.execute(<<~SQL)
          ALTER TABLE #{quote_ident(SCHEMA)}.work_order_batches
          ADD COLUMN IF NOT EXISTS superseded_count integer NOT NULL DEFAULT 0
        SQL
        destination.execute(<<~SQL)
          CREATE UNIQUE INDEX IF NOT EXISTS work_order_batches_commit_idx
          ON #{quote_ident(SCHEMA)}.work_order_batches (commit_id)
        SQL
        destination.execute(<<~SQL)
          CREATE TABLE IF NOT EXISTS #{quote_ident(SCHEMA)}.work_order_attempts (
            id bigserial PRIMARY KEY,
            work_order_id text NOT NULL,
            stream_id text NOT NULL,
            "partition" text NOT NULL,
            batch_no integer NOT NULL,
            status text NOT NULL,
            error text,
            started_at timestamptz NOT NULL,
            finished_at timestamptz
          )
        SQL
        # Exactly one business receipt per work order, regardless of how many
        # streams or stores contribute to it. The (work_order_id) primary key,
        # plus a unique receipt id, make duplicate acceptance impossible.
        destination.execute(<<~SQL)
          CREATE TABLE IF NOT EXISTS #{quote_ident(SCHEMA)}.work_order_receipts (
            work_order_id text PRIMARY KEY,
            receipt_id text NOT NULL UNIQUE,
            status text NOT NULL DEFAULT 'approved',
            approved_rows bigint NOT NULL DEFAULT 0,
            written_rows bigint NOT NULL DEFAULT 0,
            written_batches integer NOT NULL DEFAULT 0,
            total_batches integer NOT NULL DEFAULT 0,
            scope_json text NOT NULL DEFAULT '[]',
            first_row_no bigint,
            last_row_no bigint,
            first_key text,
            last_key text,
            complete boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL,
            updated_at timestamptz NOT NULL
          )
        SQL
        # Rules are applied once when the approved source version is frozen, so
        # a later resume reads stored values rather than re-running the rule.
        destination.execute(<<~SQL)
          CREATE TABLE IF NOT EXISTS #{quote_ident(SCHEMA)}.row_versions (
            target_table text NOT NULL,
            key_json text NOT NULL,
            work_order_id text NOT NULL,
            version_no bigint NOT NULL,
            updated_at timestamptz NOT NULL,
            PRIMARY KEY (target_table, key_json)
          )
        SQL
        destination.execute(<<~SQL)
          CREATE UNIQUE INDEX IF NOT EXISTS work_orders_stream_name_idx
          ON #{quote_ident(SCHEMA)}.work_orders (work_order_id, stream_name)
        SQL
        destination.execute(<<~SQL)
          CREATE INDEX IF NOT EXISTS work_orders_target_idx
          ON #{quote_ident(SCHEMA)}.work_orders (work_order_id, target_table)
        SQL
        destination.execute("CREATE SEQUENCE IF NOT EXISTS #{quote_ident(SCHEMA)}.work_order_version_seq")
      end
    end

    def next_version
      destination.execute("SELECT nextval('#{SCHEMA}.work_order_version_seq') AS value").first["value"].to_i
    end

    # --- work-order definitions ------------------------------------------

    def work_order(work_order_id, stream_id)
      destination.execute(<<~SQL, [work_order_id, stream_id]).first
        SELECT * FROM #{quote_ident(SCHEMA)}.work_orders
        WHERE work_order_id = $1 AND stream_id = $2
      SQL
    end

    def update_batch_rows(work_order_id, stream_id, batch_rows)
      destination.execute(<<~SQL, [batch_rows, work_order_id, stream_id])
        UPDATE #{quote_ident(SCHEMA)}.work_orders
        SET batch_rows = $1
        WHERE work_order_id = $2 AND stream_id = $3
      SQL
    end

    # Re-number the frozen snapshot's batches at a new size. Only allowed while
    # the stream has no committed batches, so every approved row is still
    # unclaimed.
    def renumber_snapshot(snapshot_table, batch_rows)
      destination.execute(<<~SQL, [batch_rows])
        UPDATE #{quote_qualified(snapshot_table)} s
        SET pgsync_batch_no = n.pgsync_batch_no
        FROM (
          SELECT pgsync_row_no,
                 ((ROW_NUMBER() OVER (PARTITION BY pgsync_partition ORDER BY pgsync_row_no) - 1) / $1::integer)::integer AS pgsync_batch_no
          FROM #{quote_qualified(snapshot_table)}
        ) n
        WHERE s.pgsync_row_no = n.pgsync_row_no
      SQL
    end

    def update_batch_total(work_order_id, stream_id, total)
      destination.execute(<<~SQL, [total, work_order_id, stream_id])
        UPDATE #{quote_ident(SCHEMA)}.work_orders
        SET batch_total = $1
        WHERE work_order_id = $2 AND stream_id = $3
      SQL
    end

    def work_order_by_name(work_order_id, stream_name)
      destination.execute(<<~SQL, [work_order_id, stream_name]).first
        SELECT * FROM #{quote_ident(SCHEMA)}.work_orders
        WHERE work_order_id = $1 AND stream_name = $2
      SQL
    end

    # Mark rows this work order actually wrote. Used by the audit to distinguish
    # the approved source scope from the written scope without rescanning data.
    def written_rows_summary(work_order_id)
      destination.execute(<<~SQL, [work_order_id]).to_a
        SELECT stream_id, "partition" AS partition, SUM(written_count) AS written_rows,
               SUM(superseded_count) AS superseded_rows
        FROM #{quote_ident(SCHEMA)}.work_order_batches
        WHERE work_order_id = $1 AND status = 'done'
        GROUP BY stream_id, "partition"
        ORDER BY stream_id, "partition"
      SQL
    end

    def work_orders(work_order_id)
      destination.execute(<<~SQL, [work_order_id]).to_a
        SELECT * FROM #{quote_ident(SCHEMA)}.work_orders
        WHERE work_order_id = $1
        ORDER BY stream_name
      SQL
    end

    # Every stream in one work order shares a single approval version. This
    # keeps a newer work order's rows identifiable no matter which stream wrote
    # them, and prevents a stream from superseding its sibling.
    def work_order_version(work_order_id)
      row = destination.execute(<<~SQL, [work_order_id]).first
        SELECT MAX(version_no) AS version FROM #{quote_ident(SCHEMA)}.work_orders
        WHERE work_order_id = $1
      SQL
      version = row && row["version"]
      version && version.to_i > 0 ? version.to_i : nil
    end

    def insert_work_order(attributes)
      sql = <<~SQL
        INSERT INTO #{quote_ident(SCHEMA)}.work_orders
          (work_order_id, stream_id, stream_name, source_table, target_table,
           filter_sql, columns_json, partition_key, batch_rows, source_digest,
           snapshot_digest, approved_rows, batch_total, approved_at,
           snapshot_table, version_no)
        VALUES
          ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, now(), $14, $15)
      SQL
      destination.execute(sql, [
        attributes[:work_order_id],
        attributes[:stream_id],
        attributes[:stream_name],
        attributes[:source_table],
        attributes[:target_table],
        attributes[:filter_sql],
        JSON.generate(attributes[:columns]),
        attributes[:partition_key],
        attributes[:batch_rows],
        attributes[:source_digest],
        attributes[:snapshot_digest],
        attributes[:approved_rows],
        attributes[:batch_total],
        attributes[:snapshot_table],
        attributes[:version_no]
      ])
    end


    # --- one receipt per work order --------------------------------------

    def create_receipt(work_order_id, receipt_id)
      destination.execute(<<~SQL, [work_order_id, receipt_id])
        INSERT INTO #{quote_ident(SCHEMA)}.work_order_receipts
          (work_order_id, receipt_id, created_at, updated_at)
        VALUES ($1, $2, now(), now())
        ON CONFLICT (work_order_id) DO NOTHING
      SQL
    end

    def receipt(work_order_id)
      destination.execute(<<~SQL, [work_order_id]).first
        SELECT * FROM #{quote_ident(SCHEMA)}.work_order_receipts
        WHERE work_order_id = $1
      SQL
    end

    def receipt_id(work_order_id)
      row = receipt(work_order_id)
      row && row["receipt_id"]
    end

    # --- approved batch plan ---------------------------------------------

    def plan(work_order)
      snapshot = quote_qualified(work_order["snapshot_table"])
      destination.execute(<<~SQL).to_a
        SELECT
          pgsync_partition AS partition,
          pgsync_batch_no AS batch_no,
          MIN(pgsync_row_no) AS first_row_no,
          MAX(pgsync_row_no) AS last_row_no,
          COUNT(*) AS row_count,
          (ARRAY_AGG(pgsync_key_json ORDER BY pgsync_row_no))[1] AS first_key,
          (ARRAY_AGG(pgsync_key_json ORDER BY pgsync_row_no DESC))[1] AS last_key
        FROM #{snapshot}
        GROUP BY pgsync_partition, pgsync_batch_no
        ORDER BY MIN(pgsync_row_no)
      SQL
    end

    # --- batch state ------------------------------------------------------

    def done_batches(work_order_id, stream_id)
      destination.execute(<<~SQL, [work_order_id, stream_id]).to_a
        SELECT * FROM #{quote_ident(SCHEMA)}.work_order_batches
        WHERE work_order_id = $1 AND stream_id = $2 AND status = 'done'
        ORDER BY "partition", batch_no
      SQL
    end

    def batch_done?(work_order_id, stream_id, partition, batch_no)
      destination.execute(<<~SQL, [work_order_id, stream_id, partition, batch_no]).any?
        SELECT 1 FROM #{quote_ident(SCHEMA)}.work_order_batches
        WHERE work_order_id = $1 AND stream_id = $2
          AND "partition" = $3 AND batch_no = $4 AND status = 'done'
      SQL
    end

    # A pending claim left by a crashed process must only be removed by the
    # run that now owns that batch. Callers hold the target-table advisory
    # lock, so clearing it here is safe and keeps the unique batch key open.
    def reset_pending_batch(work_order_id, stream_id, partition, batch_no)
      destination.execute(<<~SQL, [work_order_id, stream_id, partition, batch_no])
        DELETE FROM #{quote_ident(SCHEMA)}.work_order_batches
        WHERE work_order_id = $1 AND stream_id = $2
          AND "partition" = $3 AND batch_no = $4 AND status = 'pending'
      SQL
    end

    def record_attempt_started(work_order_id, stream_id, partition, batch_no)
      result = destination.execute(<<~SQL, [work_order_id, stream_id, partition, batch_no])
        INSERT INTO #{quote_ident(SCHEMA)}.work_order_attempts
          (work_order_id, stream_id, "partition", batch_no, status, started_at)
        VALUES ($1, $2, $3, $4, 'running', now())
        RETURNING id
      SQL
      result.first["id"].to_i
    end



    def finish_attempt(attempt_id, status, error = nil)
      destination.execute(<<~SQL, [attempt_id, status, error])
        UPDATE #{quote_ident(SCHEMA)}.work_order_attempts
        SET status = $2, error = $3, finished_at = now()
        WHERE id = $1
      SQL
    end

    def record_batch(attributes)
      sql = <<~SQL
        INSERT INTO #{quote_ident(SCHEMA)}.work_order_batches
          (work_order_id, stream_id, "partition", batch_no, first_row_no,
           last_row_no, first_key, last_key, row_count, written_count,
           superseded_count, commit_id, digest, status, committed_at)
        VALUES
          ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'done', now())
        ON CONFLICT (work_order_id, stream_id, "partition", batch_no) DO UPDATE SET
          first_row_no = EXCLUDED.first_row_no,
          last_row_no = EXCLUDED.last_row_no,
          first_key = EXCLUDED.first_key,
          last_key = EXCLUDED.last_key,
          row_count = EXCLUDED.row_count,
          written_count = EXCLUDED.written_count,
          superseded_count = EXCLUDED.superseded_count,
          commit_id = EXCLUDED.commit_id,
          digest = EXCLUDED.digest,
          status = 'done',
          committed_at = EXCLUDED.committed_at
      SQL
      destination.execute(sql, [
        attributes[:work_order_id],
        attributes[:stream_id],
        attributes[:partition],
        attributes[:batch_no],
        attributes[:first_row_no],
        attributes[:last_row_no],
        attributes[:first_key],
        attributes[:last_key],
        attributes[:row_count],
        attributes[:written_count],
        attributes[:superseded_count],
        attributes[:commit_id],
        attributes[:digest]
      ])
    end

    # A committed batch implies the work order was accepted. If its receipt row
    # was lost, recreate the same deterministic receipt instead of issuing a
    # second one.
    def restore_receipt(work_order_id, receipt_id)
      destination.execute(<<~SQL, [work_order_id, receipt_id])
        INSERT INTO #{quote_ident(SCHEMA)}.work_order_receipts
          (work_order_id, receipt_id, created_at, updated_at)
        VALUES ($1, $2, now(), now())
        ON CONFLICT (work_order_id) DO NOTHING
      SQL
    end

    # Recompute the single work-order receipt from approved streams and from
    # committed batch rows. Runs inside the batch transaction, after the batch
    # row has been written.
    def refresh_receipt(work_order_id, receipt_id = nil)
      if destination.conn.transaction_status == PG::PQTRANS_IDLE
        destination.transaction do
          destination.execute("SELECT pg_advisory_xact_lock(hashtext(#{escape("pgsync_receipt_#{work_order_id}")}))")
          restore_receipt(work_order_id, receipt_id) if receipt_id
          refresh_receipt_locked(work_order_id)
        end
      else
        # Already inside a batch transaction: the caller holds the target
        # lock, so refresh in place and let the batch commit atomically.
        restore_receipt(work_order_id, receipt_id) if receipt_id
        refresh_receipt_locked(work_order_id)
      end
    end

    def refresh_receipt_locked(work_order_id)
      streams = work_orders(work_order_id)
      total_batches = streams.sum { |stream| stream["batch_total"].to_i }
      approved_rows = streams.sum { |stream| stream["approved_rows"].to_i }

      destination.execute(<<~SQL, [work_order_id, total_batches, approved_rows])
        WITH written AS (
          SELECT
            b.stream_id,
            b."partition",
            b.batch_no,
            b.first_row_no,
            b.last_row_no,
            b.first_key,
            b.last_key,
            b.row_count,
            b.written_count,
            b.superseded_count,
            b.commit_id,
            w.stream_name
          FROM #{quote_ident(SCHEMA)}.work_order_batches b
          JOIN #{quote_ident(SCHEMA)}.work_orders w
            ON w.work_order_id = b.work_order_id AND w.stream_id = b.stream_id
          WHERE b.work_order_id = $1 AND b.status = 'done'
        )
        UPDATE #{quote_ident(SCHEMA)}.work_order_receipts r
        SET approved_rows = $3,
            written_rows = COALESCE(s.written_rows, 0),
            written_batches = COALESCE(s.written_batches, 0),
            total_batches = $2,
            scope_json = COALESCE(s.scope_json, '[]'),
            first_row_no = s.first_row_no,
            last_row_no = s.last_row_no,
            first_key = s.first_key,
            last_key = s.last_key,
            complete = CASE
              WHEN $2 = 0 THEN true
              ELSE COALESCE(s.written_batches, 0) >= $2
            END,
            status = CASE
              WHEN $2 = 0 THEN 'completed'
              WHEN COALESCE(s.written_batches, 0) >= $2 THEN 'completed'
              WHEN COALESCE(s.written_batches, 0) > 0 THEN 'partial'
              ELSE 'approved'
            END,
            updated_at = now()
        FROM (
          SELECT
            COUNT(*) AS written_batches,
            COALESCE(SUM(written_count), 0) AS written_rows,
            MIN(first_row_no) AS first_row_no,
            MAX(last_row_no) AS last_row_no,
            (ARRAY_AGG(first_key ORDER BY first_row_no))[1] AS first_key,
            (ARRAY_AGG(last_key ORDER BY last_row_no DESC))[1] AS last_key,
            COALESCE(
              json_agg(
                json_build_object(
                  'stream_id', stream_id,
                  'stream', stream_name,
                  'partition', "partition",
                  'batch_no', batch_no,
                  'first_row_no', first_row_no,
                  'last_row_no', last_row_no,
                  'first_key', first_key,
                  'last_key', last_key,
                  'row_count', row_count,
                  'written_count', written_count,
                  'superseded_count', superseded_count,
                  'commit_id', commit_id
                )
                ORDER BY stream_name, "partition", batch_no
              )::text,
              '[]'
            ) AS scope_json
          FROM written
        ) s
        WHERE r.work_order_id = $1
      SQL
    end

    def refresh_stream_status(work_order)
      work_order_id = work_order["work_order_id"]
      stream_id = work_order["stream_id"]
      total = work_order["batch_total"].to_i
      done = done_batches(work_order_id, stream_id).size
      status =
        if work_order["status"] == "completed"
          "completed"
        elsif total == 0 || done >= total
          "completed"
        elsif done == 0
          "approved"
        else
          "partial"
        end

      destination.execute(<<~SQL, [status, work_order_id, stream_id])
        UPDATE #{quote_ident(SCHEMA)}.work_orders
        SET status = $1,
            completed_at = CASE WHEN $1 = 'completed' THEN COALESCE(completed_at, now()) ELSE NULL END
        WHERE work_order_id = $2 AND stream_id = $3
      SQL
      status
    end


    def snapshot_exists?(name)
      destination.execute("SELECT to_regclass(#{escape(name)}) AS oid").first["oid"]
    end

    def drop_snapshot(name)
      destination.execute("DROP TABLE IF EXISTS #{quote_qualified(name)}")
    end

    def quote_qualified(name)
      name.to_s.split(".").map { |part| quote_ident(part) }.join(".")
    end
  end
end
