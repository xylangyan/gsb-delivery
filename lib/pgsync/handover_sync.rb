module PgSync
  # Drives one selected-row handover: introspect, find the minimum-cost plan,
  # show it to the receiving owner, persist a manifest, then execute with
  # database checks and triggers fully intact.
  class HandoverSync
    include Utils

    def initialize(source:, destination:, tasks:, opts:)
      @source = source
      @destination = destination
      @tasks = tasks
      @opts = opts
    end

    def perform
      load_metadata
      confirm_primary_keys

      manifest_file = @opts[:handover_manifest] || Manifest.path
      if File.exist?(manifest_file)
        resume(manifest_file)
      else
        start_new(manifest_file)
      end
    end

    private

    def start_new(manifest_file)
      model = Handover::Introspector.new(source: @source, destination: @destination, tasks: @tasks).build
      plan =
        begin
          Handover::Planner.new(model, row_limit: @opts[:handover]).plan
        rescue Handover::InfeasiblePlanError => e
          print_infeasible(e)
          raise
        end

      manifest = Handover::Manifest.from(model, plan)
      runner = Handover::Runner.new(destination: @destination, manifest: manifest, tasks: @tasks)
      runner.guard_no_unexpected_rows

      print_plan(plan, model)
      manifest.save(manifest_file)

      runner.verify_plan
      runner.execute
      runner.assert_complete!
      File.delete(manifest_file)
      log colorize("Handover complete: #{plan.cost} staged cell(s), #{plan.transactions.size} transaction(s)", :green)
    end

    def resume(manifest_file)
      manifest = Handover::Manifest.load(manifest_file)
      runner = Handover::Runner.new(destination: @destination, manifest: manifest, tasks: @tasks)
      index = runner.resume_index
      log "Resuming handover #{manifest.run_id} after transaction #{index + 1} of #{manifest.transactions.size}"
      runner.execute(start_index: index + 1)
      runner.assert_complete!
      File.delete(manifest_file)
      log colorize("Handover resumed and completed", :green)
    end

    def print_plan(plan, model)
      log "Handover plan (row limit #{plan.row_limit}, minimum cost #{plan.cost})"
      plan.transactions.each do |tx|
        log "Transaction #{tx.index + 1}: #{tx.row_count} row operation(s)"
        tx.ops.each do |op|
          row = model.row(op.row_id)
          detail =
            case op.kind
            when :insert
              op.stash_columns.any? ? "INSERT #{row.table} #{row.key.inspect} staging NULL on #{op.stash_columns.join(", ")}" : "INSERT #{row.table} #{row.key.inspect}"
            when :update
              "UPDATE #{row.table} #{row.key.inspect} filling #{op.fill_columns.join(", ")}"
            end
          log "  #{detail}"
        end
        if tx.stashed_after.empty?
          log "  deficiencies after commit: none"
        else
          log "  deficiencies after commit: #{tx.stashed_after.map(&:to_s).join(", ")}"
        end
      end
    end

    def print_infeasible(error)
      warning "No executable handover plan within #{@opts[:handover]} row operation(s) per transaction"
      error.rows.each do |row|
        warning "  involved row: #{row[:table]} #{row[:key].inspect}"
      end
      error.reasons.each { |reason| warning "  blocking constraint: #{reason}" }
    end

    def load_metadata
      source_columns = columns(@source)
      destination_columns = columns(@destination)
      destination_primary_keys = primary_keys

      @tasks.each do |task|
        task.from_columns = source_columns[task.table] || []
        task.to_columns = destination_columns[task.table] || []
        task.to_primary_key = destination_primary_keys[task.table] || []
      end
    end

    def confirm_primary_keys
      @tasks.each do |task|
        raise Error, "Primary key required for handover: #{task_name(task)}" if task.to_primary_key.empty?
      end
    end

    def columns(data_source)
      query = <<~SQL
        SELECT table_schema AS schema, table_name AS table, column_name AS column, data_type AS type,
               is_nullable AS nullable
        FROM information_schema.columns
        WHERE is_generated = 'NEVER'
        ORDER BY 1, 2, 3
      SQL
      data_source.execute(query).group_by { |r| Table.new(r["schema"], r["table"]) }.map do |k, v|
        [k, v.map { |r| {name: r["column"], type: r["type"], nullable: r["nullable"] == "YES"} }]
      end.to_h
    end

    def primary_keys
      query = <<~SQL
        SELECT nspname AS schema, relname AS table, pg_attribute.attname AS column, pg_index.indkey
        FROM pg_index, pg_class, pg_attribute, pg_namespace
        WHERE indrelid = pg_class.oid
          AND pg_class.relnamespace = pg_namespace.oid
          AND pg_attribute.attrelid = pg_class.oid
          AND pg_attribute.attnum = any(pg_index.indkey)
          AND indisprimary
      SQL
      @destination.execute(query).group_by { |r| Table.new(r["schema"], r["table"]) }.map do |k, v|
        [k, v.sort_by { |r| r["indkey"].split(" ").index(r["attnum"]) }.map { |r| r["column"] }]
      end.to_h
    end
  end
end
