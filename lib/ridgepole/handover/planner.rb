# frozen_string_literal: true

module Ridgepole
  module Handover
    # A single catalog-proven step. Actions are structured, not free-form SQL,
    # so the same plan can be executed live, simulated offline, or replayed.
    Action = Struct.new(:id, :kind, :table, :parent, :object_name, :params, :sql,
                        :authorization, keyword_init: true) do
      def to_h
        {
          'id' => id,
          'kind' => kind.to_s,
          'table' => table,
          'parent' => parent,
          'object' => object_name,
          'authorization' => authorization,
          'sql' => Array(sql),
          'params' => params || {},
        }
      end
    end

    # Derives, from catalog facts alone, what each table has left to do and
    # whether an approved window can accept it tonight.
    #
    # The planner never advances because a previous plan said so: an action
    # exists only if the catalog proves its effect is still missing.
    class Planner
      attr_reader :manifest, :catalog

      def initialize(manifest, catalog)
        @manifest = manifest
        @catalog = catalog
      end

      def plans
        @manifest.tables.values.map { |table| table_plan(table) }
      end

      def table_plan(table)
        {
          'table' => table.name,
          'child_table' => table.child_table,
          'old_parent' => table.old_parent,
          'new_parent' => table.new_parent,
          'policy' => table.policy,
          'index' => index_state(table),
          'verify' => verify_state(table),
          'retire' => retire_state(table),
          'checks' => table_checks(table),
        }
      end

      # Tables that need one verification slot tonight: verification is not
      # done, a valid index exists, the new parent is valid, the row check
      # passed, and the window authorizes a handover for this table.
      def verification_candidates(window)
        @manifest.tables.values.filter_map do |table|
          auth = window.authorization_for(table.name, 'handover')
          next unless auth
          next unless verification_ready?(table)
          next if verify_state(table)['done']

          {
            'table' => table.name,
            'authorization' => auth.id,
            'policy' => table.policy,
          }
        end
      end

      def policy_allows_night?(table, night)
        case table.policy
        when 'final_night_only'
          night == @manifest.final_night
        when 'early_when_old_parent_valid'
          true
        when 'any_authorized_window'
          true
        else
          false
        end
      end

      def window_decision(window, night)
        candidates = verification_candidates(window).select do |candidate|
          policy_allows_night?(@manifest.table(candidate['table']), night)
        end
        capacity = window.capacity

        if candidates.size <= capacity
          {
            'outcome' => candidates.empty? ? 'idle' : 'accepted',
            'capacity' => capacity,
            'accepted' => candidates,
            'rejected' => [],
          }
        else
          rejected = candidates.map do |candidate|
            candidate.merge('reason' => 'verification_slot_conflict')
          end
          {
            'outcome' => 'conflict',
            'capacity' => capacity,
            'accepted' => [],
            'rejected' => rejected,
            'conflict' => {
              'capacity' => capacity,
              'verification_slots' => window.verification_slots,
              'sign_off_items' => window.sign_off_items,
              'authorizations' => candidates.map { |candidate| candidate['authorization'] },
              'tables' => candidates.map { |candidate| candidate['table'] },
              'message' => "cannot complete #{candidates.map { |candidate| "`#{candidate['table']}`" }.join(' and ')} on #{night}: " \
                           "authorizations #{candidates.map { |candidate| "`#{candidate['authorization']}`" }.join(', ')} " \
                           "share #{capacity} verification slot (verification_slots=#{window.verification_slots}, sign_off_items=#{window.sign_off_items})",
            },
          }
        end
      end

      # Index preparation is not slot-bound: a table may build its index on any
      # night a `prepare` or `handover` authorization allows, even when its
      # verification slot is not granted tonight. Verification itself is only
      # emitted for the accepted tables, one table per available slot.
      def actions_for(window, night, decision)
        actions = []
        accepted_tables = decision['accepted'].map { |candidate| candidate['table'] }

        @manifest.tables.each_value do |table|
          next unless index_authorized?(table, window)

          actions.concat(index_actions(table, window))
        end

        accepted_tables.each do |name|
          table = @manifest.table(name)
          actions.concat(verify_actions(table, window))
        end

        actions.concat(retire_actions(window, night))
        actions
      end

      def index_authorized?(table, window)
        !window.authorization_for(table.name, 'prepare').nil? ||
          !window.authorization_for(table.name, 'handover').nil?
      end

      # --- index ------------------------------------------------------------

      def index_state(table)
        final = @catalog.index(table.index['table'], table.index['name'])
        staging = @catalog.index(table.index['table'], SQL.staging_index_name(table))

        state =
          if final&.valid?
            'valid_final'
          elsif staging&.valid?
            'valid_staging'
          elsif final
            'invalid_final'
          elsif staging
            'invalid_staging'
          else
            'missing'
          end

        {
          'state' => state,
          'final_name' => table.index['name'],
          'staging_name' => SQL.staging_index_name(table),
          'final' => final&.identity,
          'staging' => staging&.identity,
          'ready' => %w[valid_final valid_staging].include?(state),
          'final_named' => state == 'valid_final',
        }
      end

      def index_actions(table, window)
        final = @catalog.index(table.index['table'], table.index['name'])
        staging = @catalog.index(table.index['table'], SQL.staging_index_name(table))
        auth = window.authorization_for(table.name, 'prepare') || window.authorization_for(table.name, 'handover')
        actions = []

        if final&.valid?
          if staging
            actions << action(table, :drop_index, SQL.staging_index_name(table), window, auth,
                              {}, [SQL.drop_index(SQL.staging_index_name(table))])
          end
          return actions
        end

        if staging&.valid?
          actions << action(table, :rename_index, table.index['name'], window, auth,
                            { 'from' => staging.name, 'to' => table.index['name'] },
                            [SQL.rename_index(staging.name, table.index['name'])])
          return actions
        end

        if final && !final.valid?
          actions << action(table, :drop_index, final.name, window, auth,
                            {}, [SQL.drop_index(final.name)])
        end

        if staging && !staging.valid?
          actions << action(table, :drop_index, staging.name, window, auth,
                            {}, [SQL.drop_index(staging.name)])
        end

        actions << action(table, :create_index_concurrently, SQL.staging_index_name(table), window, auth,
                          { 'columns' => table.index['columns'], 'unique' => table.index['unique'],
                            'table' => table.index['table'] },
                          [SQL.create_staging_index(table)])
        actions << action(table, :rename_index, table.index['name'], window, auth,
                          { 'from' => SQL.staging_index_name(table), 'to' => table.index['name'] },
                          [SQL.rename_index(SQL.staging_index_name(table), table.index['name'])])
        actions
      end

      # --- verification -----------------------------------------------------

      def verify_state(table)
        fk = @catalog.foreign_key(table.child_table, table.foreign_key)
        check = @catalog.relation_check(table.child_table, table.new_parent)
        parent = @catalog.relation(table.new_parent)

        state =
          if fk && fk.to_table == table.new_parent && fk.valid?
            'done'
          elsif !parent&.valid?
            'parent_missing'
          elsif !index_state(table)['final_named']
            'index_not_ready'
          elsif check.nil?
            'relation_check_missing'
          elsif !check.ok?
            'relation_mismatch'
          elsif fk && fk.to_table != table.new_parent
            'fk_points_elsewhere'
          elsif fk && !fk.valid?
            'fk_not_validated'
          else
            'ready'
          end

        {
          'state' => state,
          'done' => state == 'done',
          # Eligible to consume a verification slot tonight: the prerequisites
          # that cannot be repaired inside the slot itself are already met.
          'ready' => slot_eligible?(fk, check, parent),
          'foreign_key' => fk&.identity,
          'foreign_key_to' => fk&.to_table,
          'relation_check' => check && {
            'orphans' => check.orphans,
            'table' => check.table,
            'parent' => check.parent,
            'source' => check.source,
            'checked_at' => check.checked_at&.utc&.iso8601,
          },
          'parent' => parent&.identity,
        }
      end

      def slot_eligible?(fk, check, parent)
        parent&.valid? == true && check&.ok? == true && (fk.nil? || fk.to_table.to_s == parent.name.to_s)
      end

      # A table may enter a verification slot only when its index carries the
      # final name: a staging name, or an INVALID index with the final name,
      # cannot authenticate anything yet.
      def verification_ready?(table)
        verify_state(table)['ready'] == true && index_state(table)['final_named'] == true
      end

      def verify_actions(table, window)
        auth = window.authorization_for(table.name, 'handover')
        fk = @catalog.foreign_key(table.child_table, table.foreign_key)
        actions = []

        if fk && fk.to_table != table.new_parent
          actions << action(table, :drop_foreign_key, fk.name, window, auth,
                            { 'foreign_key' => fk.name },
                            [SQL.drop_foreign_key(table.child_table, fk.name)])
          fk = nil
        end

        unless fk
          actions << action(table, :add_foreign_key, table.foreign_key, window, auth,
                            { 'parent' => table.new_parent,
                              'columns' => table.relation_check['child_columns'],
                              'ref_columns' => table.relation_check['parent_columns'] },
                            [SQL.add_foreign_key(table.child_table, table.new_parent,
                                                 table.relation_check['child_columns'],
                                                 table.relation_check['parent_columns'],
                                                 table.foreign_key)])
        end

        unless fk&.valid?
          actions << action(table, :validate_foreign_key, table.foreign_key, window, auth,
                            { 'orphans' => @catalog.relation_check(table.child_table, table.new_parent)&.orphans },
                            [SQL.validate_foreign_key(table.child_table, table.foreign_key)])
        end

        actions
      end

      # --- retirement -------------------------------------------------------

      def retire_state(table)
        parent = @catalog.relation(table.old_parent)
        clients = @catalog.clients_writing(table.old_parent)

        state =
          if parent.nil? || parent.retired?
            'done'
          elsif !clients.empty?
            'blocked_clients'
          elsif !verify_state(table)['done']
            'blocked_relation'
          else
            'pending'
          end

        {
          'state' => state,
          'done' => state == 'done',
          'old_parent' => parent&.identity,
          'retirement_not_before' => @manifest.retirement_not_before.to_s,
          'reason' => @manifest.retirement_reason,
          'clients_writing_old_parent' => clients.map do |client|
            { 'name' => client.name, 'state' => client.state, 'last_write' => client.last_write }
          end,
          'foreign_keys_pointing_to_old_parent' => @catalog.foreign_keys_pointing_to(table.old_parent).map(&:identity),
        }
      end

      def retire_actions(window, night)
        actions = []

        @manifest.tables.each_value do |table|
          next unless retire_state(table)['state'] == 'pending'

          auth = window.retire_authorization_for(table.old_parent)
          next unless auth

          next if night < @manifest.retirement_not_before

          actions.concat(retirement_actions_for(table, window, auth))
        end

        actions
      end

      def retirement_actions_for(table, window, auth)
        actions = []
        blockers = []

        @catalog.foreign_keys_pointing_to(table.old_parent).each do |foreign_key|
          if foreign_key.table == table.child_table
            actions << action(table, :drop_foreign_key, foreign_key.name, window, auth,
                              { 'foreign_key' => foreign_key.name, 'parent' => table.old_parent },
                              [SQL.drop_foreign_key(table.child_table, foreign_key.name)])
          else
            blockers << foreign_key
          end
        end

        if blockers.empty?
          actions << action(table, :retire_parent, table.old_parent, window, auth,
                            { 'parent' => table.old_parent },
                            [SQL.drop_relation(table.old_parent)])
        end

        actions
      end

      # --- checks -----------------------------------------------------------

      def table_checks(table)
        {
          'old_parent_present' => @catalog.relation_exists?(table.old_parent),
          'old_parent_valid' => @catalog.relation_valid?(table.old_parent),
          'new_parent_present' => @catalog.relation_exists?(table.new_parent),
          'new_parent_valid' => @catalog.relation_valid?(table.new_parent),
          'child_table_present' => @catalog.relation_exists?(table.child_table),
          'old_foreign_keys' => @catalog.foreign_keys_to(table.child_table, table.old_parent).map(&:identity),
          'new_foreign_keys' => @catalog.foreign_keys_to(table.child_table, table.new_parent).map(&:identity),
          'clients_writing_old_parent' => @catalog.clients_writing(table.old_parent).map(&:name),
        }
      end

      private

      def action(table, kind, object_name, window, authorization, params, sql)
        Action.new(
          id: "#{table.name}/#{kind}:#{object_name}",
          kind: kind,
          table: table.name,
          parent: params['parent'],
          object_name: object_name,
          params: params,
          sql: sql,
          authorization: authorization&.id
        )
      end
    end
  end
end
