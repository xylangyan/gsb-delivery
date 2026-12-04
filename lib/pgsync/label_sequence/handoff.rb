module PgSync
  module LabelSequence
    # Orchestrates a label-sequence handoff against the destination database.
    #
    # Phase 1 (read-only): manifest + sequence metadata + occupancy -> Planner
    # Phase 2 (one transaction): advisory write-stop locks, snapshot re-check,
    #          setval positioning, and verification against the real next value
    class Handoff
      include Utils

      def initialize(destination:, manifest_path:, apply: true, output: nil)
        @destination = destination
        @manifest = Manifest.load(manifest_path)
        @apply = apply
        @output = output || $stderr
      end

      def perform
        snapshot = build_snapshot
        plan = Planner.new(
          states: snapshot.transform_values { |s| s[:state] },
          demands: snapshot.transform_values { |s| s[:demand] },
          occupancy: snapshot.transform_values { |s| s[:occupancy] },
          order: @manifest.order,
          claims: snapshot.transform_values { |s| s[:claims] }
        ).plan

        explain(plan)
        apply(plan, snapshot) if @apply
        plan
      end

      private

      def build_snapshot
        metadata = sequence_metadata

        @manifest.entries.each_with_object({}) do |entry, acc|
          state = build_state(entry, metadata)
          occupancy = collect_occupancy(entry, state) + entry.reserved_ranges
          acc[entry.key] = {
            state: state,
            demand: entry.guarantee,
            claims: entry.claims.map { |claim| {table: claim.table, count: claim.count} },
            occupancy: occupancy,
            signature: signature_for(state, occupancy)
          }
        end
      end

      def sequence_metadata
        query = <<~SQL
          SELECT
            n.nspname AS schema,
            c.relname AS name,
            s.seqincrement AS increment,
            s.seqmin AS min_value,
            s.seqmax AS max_value,
            s.seqcycle AS cycle,
            s.seqcache AS cache_size
          FROM pg_sequence s
          INNER JOIN pg_class c ON c.oid = s.seqrelid
          INNER JOIN pg_namespace n ON n.oid = c.relnamespace
        SQL
        @destination.execute(query).each_with_object({}) do |row, acc|
          acc["#{row["schema"]}.#{row["name"]}"] = row
        end
      end

      def build_state(entry, metadata)
        row = metadata[entry.key]
        raise Error, "Sequence not found in destination: #{entry.key}" unless row

        current = @destination.execute("SELECT last_value, is_called FROM #{quote_ident_full(entry.sequence)}").first
        state = SequenceState.new(
          key: entry.key,
          increment: row["increment"].to_i,
          last_value: current["last_value"].to_i,
          is_called: truthy?(current["is_called"]),
          cache_size: row["cache_size"].to_i,
          cycle: truthy?(row["cycle"]),
          min_value: row["min_value"].to_i,
          max_value: row["max_value"].to_i
        )
        # rejected in the planning phase, before any data or sequence is touched
        state.validate!
        state
      end

      # exact on-phase occupied points, merged into contiguous blocks server-side;
      # individual numbers are never pulled into Ruby or tested one by one
      def collect_occupancy(entry, state)
        return [] if entry.occupancy_sources.empty?

        union = entry.occupancy_sources.map do |source|
          "SELECT #{quote_ident(source.column)} AS v FROM #{quote_relation(source.table)}"
        end.join(" UNION ALL ")

        query = <<~SQL
          WITH points AS (
            SELECT DISTINCT v
            FROM (#{union}) occupied
            WHERE v IS NOT NULL
              AND v >= $1
              AND (v - $1) % $2 = 0
          ), grouped AS (
            SELECT v, v - row_number() OVER (ORDER BY v) * $2 AS group_id
            FROM points
          )
          SELECT min(v) AS lo, max(v) AS hi
          FROM grouped
          GROUP BY group_id
          ORDER BY 1
        SQL
        @destination.execute(query, [state.original_next, state.increment]).map do |row|
          NumberRange.new(row["lo"].to_i, row["hi"].to_i)
        end
      end

      def apply(plan, snapshot)
        @destination.transaction do
          plan.assignments.each { |assignment| lock_sequence(assignment.key) }
          recheck(snapshot)
          plan.assignments.each { |assignment| position(assignment, snapshot.fetch(assignment.key).fetch(:state)) }
        end
      end

      def lock_sequence(key)
        schema, name = key.split(".", 2)
        @destination.execute(
          "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
          [schema, name]
        )
      end

      # occupancy and sequence state must still match the version we planned on
      def recheck(snapshot)
        metadata = sequence_metadata
        snapshot.each do |key, planned|
          entry = @manifest.entries.find { |e| e.key == key }
          state = build_state(entry, metadata)
          occupancy = collect_occupancy(entry, state) + entry.reserved_ranges
          next if signature_for(state, occupancy) == planned[:signature]

          raise Error, "Handoff aborted: #{key} changed between planning and write (occupancy or sequence state no longer matches)"
        end
      end

      def position(assignment, state)
        entry = @manifest.entries.find { |e| e.key == assignment.key }
        sequence = entry.sequence
        start = assignment.start

        if start - assignment.increment >= state.min_value
          # last_value = start - increment, is_called = true -> next nextval is start
          @destination.execute(
            "SELECT setval(#{escape(quote_ident_full(sequence))}, #{escape(start - assignment.increment)}, true)"
          )
        else
          # is_called = false makes the next nextval() return start itself
          @destination.execute(
            "SELECT setval(#{escape(quote_ident_full(sequence))}, #{escape(start)}, false)"
          )
        end

        actual = actual_next(sequence, state.increment)
        unless actual == start
          raise Error, "Handoff aborted: #{assignment.key} real next value is #{actual}, expected #{start}"
        end
      end

      def actual_next(sequence, increment)
        row = @destination.execute("SELECT last_value, is_called FROM #{quote_ident_full(sequence)}").first
        is_called = truthy?(row["is_called"])
        is_called ? row["last_value"].to_i + increment : row["last_value"].to_i
      end

      def signature_for(state, occupancy)
        [
          state.last_value,
          state.is_called,
          state.increment,
          state.cache_size,
          state.cycle,
          state.min_value,
          state.max_value,
          occupancy.map(&:to_a)
        ]
      end

      def quote_relation(relation)
        parts = relation.split(".")
        raise Error, "Fully qualify table names in the handoff file: #{relation}" unless parts.size == 2
        parts.map { |part| quote_ident(part) }.join(".")
      end

      def truthy?(value)
        value == true || value == "t" || value == 1
      end

      def explain(plan)
        log "Label handoff plan (domain: #{@manifest.label_domain})"
        plan.assignments.each do |assignment|
          log "  #{assignment.key}: start #{assignment.start}, #{assignment.count} value(s), window #{assignment.start}..#{assignment.high} step #{assignment.increment}"
          assignment.claims.each do |claim|
            log "    claim #{claim[:table]}: #{claim[:count]}"
          end
        end

        return if plan.rejections.empty?

        log "  Rejected earlier starts:"
        plan.rejections.group_by { |rejection| [rejection.key, rejection.details.label, rejection.reason] }.each do |(key, _label, reason), rejections|
          starts = rejections.map(&:rejected_start).minmax
          shown = starts.first == starts.last ? starts.first.to_s : "#{starts.first}..#{starts.last}"
          log "    #{key}: start #{shown} -> #{reason}"
        end
      end

      def log(message = nil)
        @output.puts message
      end
    end
  end
end
