# frozen_string_literal: true

module Ridgepole
  module Handover
    # Orchestrates one nightly handover pass.
    #
    #   1. observe the catalog (live) or accept a supplied catalog (offline)
    #   2. derive per-table progress and tonight's window decision
    #   3. run accepted actions, re-observing after each live statement
    #   4. append a ledger record with the facts observed before and after
    #
    # A night without a legitimate window makes no writes and keeps the current
    # working state; it records the conflicting authorizations instead.
    class Runner
      attr_reader :manifest, :ledger, :connection, :final_catalog

      def initialize(manifest, ledger: nil, connection: nil)
        @manifest = manifest
        @connection = connection
        @ledger = ledger || Ledger.new(File.join(DefaultPaths.ledger_dir(manifest), 'ledger.jsonl'))
      end

      def night(night, catalog:, dry_run: false, record: true)
        date = normalize_night(night)
        observed = catalog
        planner = Planner.new(@manifest, observed)
        window = @manifest.window_for(date)

        unless window
          @final_catalog = observed
          return finish(date, observed, observed, planner, nil, nil,
                        'no_window',
                        "no approved window is registered for #{date}", record, dry_run,
                        extra: { 'warnings' => ["no approved window is registered for #{date}"] })
        end

        decision = planner.window_decision(window, date)

        unless decision['outcome'] == 'accepted' || decision['outcome'] == 'idle'
          @final_catalog = observed
          return finish(date, observed, observed, planner, window, decision, 'conflict',
                        decision.dig('conflict', 'message'), record, dry_run,
                        extra: { 'conflict' => decision['conflict'] })
        end

        actions = planner.actions_for(window, date, decision)
        observed_snapshot = observed.deep_copy
        executor = Executor.new(@manifest, connection: @connection, catalog: observed, dry_run: dry_run)
        execution = executor.run(actions)
        after = executor.final_catalog
        @final_catalog = after

        status =
          if execution['errors'].any?
            'failed'
          elsif !dry_run && !decision['accepted'].empty?
            'accepted'
          elsif !decision['accepted'].empty?
            'rehearsed'
          else
            'idle'
          end

        finish(date, observed_snapshot, after.deep_copy, Planner.new(@manifest, after), window,
               decision, status, nil, record, dry_run, execution: execution)
      end

      private

      def normalize_night(night)
        case night
        when Date then night
        when Time then night.to_date
        else Date.parse(night.to_s)
        end
      rescue ArgumentError
        raise Error, "invalid night: #{night.inspect}"
      end

      def finish(date, before, after, planner, window, decision, status, note, record, dry_run, extra: {}, execution: nil)
        entry = {
          'night' => date.to_s,
          'handover_id' => @manifest.handover_id,
          'manifest_digest' => @manifest.digest,
          'database' => before.database,
          'mode' => dry_run ? 'rehearsal' : (live? ? 'live' : 'rehearsal'),
          'status' => status,
          'note' => note,
          'window' => window && {
            'id' => window.id,
            'night' => window.night.to_s,
            'verification_slots' => window.verification_slots,
            'sign_off_items' => window.sign_off_items,
          },
          'decision' => decision,
          'before' => summarize(planner_for(before)),
          'after' => summarize(planner_for(after)),
          'writes' => execution ? write_records(execution) : [],
          'actions' => decision ? decision_actions(decision) : [],
        }.merge(stringify(extra))

        record_entry(entry) if record
        entry
      end

      def planner_for(catalog)
        Planner.new(@manifest, catalog)
      end

      def live?
        !@connection.nil?
      end

      def summarize(planner)
        {
          'catalog_digest' => planner.catalog.digest,
          'captured_at' => planner.catalog.captured_at&.utc&.iso8601,
          'tables' => planner.plans,
        }
      end

      def write_records(execution)
        %w[applied rehearsed skipped errors].flat_map do |bucket|
          execution[bucket].map { |record| record.merge('bucket' => bucket) }
        end
      end

      def decision_actions(decision)
        decision['accepted'].map { |candidate| candidate.merge('decision' => 'accepted') } +
          decision['rejected'].map { |candidate| candidate.merge('decision' => 'rejected') }
      end

      def record_entry(entry)
        @ledger.append(entry)
      end

      def stringify(value)
        case value
        when Hash
          value.each_with_object({}) { |(key, item), hash| hash[key.to_s] = stringify(item) }
        when Array
          value.map { |item| stringify(item) }
        else
          value
        end
      end
    end
  end
end
