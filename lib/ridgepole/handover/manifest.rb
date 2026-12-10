# frozen_string_literal: true

module Ridgepole
  module Handover
    class Error < StandardError; end
    class ManifestError < Error; end

    # The manifest is the only human input. It names the real catalog objects,
    # the approved nightly windows and the authorizations that exist for each.
    class Manifest
      POLICIES = %w[final_night_only early_when_old_parent_valid any_authorized_window].freeze
      TABLE_ACTIONS = %w[prepare handover].freeze
      ACTIONS = (TABLE_ACTIONS + %w[retire]).freeze

      TableConfig = Struct.new(
        :name, :child_table, :old_parent, :new_parent, :foreign_key, :index,
        :policy, :relation_check, keyword_init: true
      )

      Authorization = Struct.new(:id, :window_id, :night, :table, :parent, :actions,
                                 keyword_init: true) do
        def retire?
          actions.include?('retire')
        end

        def allows?(action)
          actions.include?(action.to_s)
        end
      end

      Window = Struct.new(:id, :night, :verification_slots, :sign_off_items,
                          :authorizations, keyword_init: true) do
        def capacity
          [verification_slots, sign_off_items].min
        end

        def authorization_for(table, action)
          authorizations.find do |authorization|
            authorization.table == table.to_s && authorization.allows?(action)
          end
        end

        def retire_authorization_for(parent)
          authorizations.find do |authorization|
            authorization.retire? && authorization.parent == parent.to_s
          end
        end
      end

      attr_reader :path, :data, :handover_id, :final_night, :retirement_not_before,
                  :retirement_reason, :tables, :windows

      def self.load(path)
        raise ManifestError, "manifest not found: #{path}" unless File.file?(path)

        raw =
          if File.extname(path).casecmp('.json').zero?
            JSON.parse(File.read(path))
          else
            YAML.safe_load(File.read(path), permitted_classes: [Date, Time], aliases: true)
          end

        new(raw, path: path)
      end

      def initialize(data, path: nil)
        @path = path
        @data = keys_to_s(data)
        check_root!
        @handover_id = @data['handover_id'].to_s
        @final_night = parse_date(@data['final_night'], 'final_night')
        @retirement_not_before = parse_date(@data.dig('retirement', 'not_before'), 'retirement.not_before')
        @retirement_reason = @data.dig('retirement', 'reason')
        @tables = build_tables
        @windows = build_windows
        check_references!
      end

      def table(name)
        @tables[name.to_s]
      end

      def table_names
        @tables.keys
      end

      def window_by_id(id)
        @windows.find { |window| window.id == id }
      end

      def window_for(night)
        date = parse_date(night, 'night')
        @windows.find { |window| window.night == date }
      end

      def sorted_windows
        @windows.sort_by(&:night)
      end

      def windows_on_or_after(night)
        sorted_windows.select { |window| window.night >= parse_date(night, 'night') }
      end

      def authorizations
        @windows.flat_map(&:authorizations)
      end

      def digest
        Canonical.digest(@data)
      end

      private

      def check_root!
        %w[handover_id final_night tables windows retirement].each do |key|
          raise ManifestError, "manifest is missing `#{key}`" unless @data.key?(key)
        end
        raise ManifestError, '`tables` must be a non-empty mapping' unless @data['tables'].is_a?(Hash) && !@data['tables'].empty?
        raise ManifestError, '`windows` must be a non-empty array' unless @data['windows'].is_a?(Array) && !@data['windows'].empty?
        raise ManifestError, '`retirement` must be a mapping' unless @data['retirement'].is_a?(Hash)
      end

      def build_tables
        @data['tables'].each_with_object({}) do |(name, raw), tables|
          raise ManifestError, "table `#{name}` must be a mapping" unless raw.is_a?(Hash)

          tables[name.to_s] = build_table(name.to_s, raw)
        end
      end

      def build_table(name, raw)
        %w[child_table old_parent new_parent foreign_key index].each do |key|
          raise ManifestError, "table `#{name}` is missing `#{key}`" unless raw[key]
        end

        index = raw['index']
        raise ManifestError, "table `#{name}` `index` must be a mapping" unless index.is_a?(Hash)
        %w[name columns].each { |key| raise ManifestError, "table `#{name}` index is missing `#{key}`" unless index[key] }
        raise ManifestError, "table `#{name}` index columns must be a non-empty array" unless index['columns'].is_a?(Array) && !index['columns'].empty?

        verification = raw['verification'] || {}
        policy = verification.is_a?(Hash) ? verification['policy'] : verification
        policy = (policy || 'any_authorized_window').to_s
        raise ManifestError, "table `#{name}` has unknown verification policy `#{policy}`" unless POLICIES.include?(policy)

        relation = raw['relation_check'] || {}
        child_columns = relation['child_columns'] || index['columns']
        parent_columns = relation['parent_columns'] || ['id']
        raise ManifestError, "table `#{name}` relation_check child_columns must be an array" unless child_columns.is_a?(Array)
        raise ManifestError, "table `#{name}` relation_check parent_columns must be an array" unless parent_columns.is_a?(Array)
        if child_columns.size != parent_columns.size
          raise ManifestError, "table `#{name}` relation_check column counts differ"
        end

        TableConfig.new(
          name: name,
          child_table: raw['child_table'].to_s,
          old_parent: raw['old_parent'].to_s,
          new_parent: raw['new_parent'].to_s,
          foreign_key: raw['foreign_key'].to_s,
          index: {
            'name' => index['name'].to_s,
            'table' => (index['table'] || raw['child_table']).to_s,
            'columns' => index['columns'].map(&:to_s),
            'unique' => index['unique'] ? true : false,
          },
          policy: policy,
          relation_check: {
            'child_columns' => child_columns.map(&:to_s),
            'parent_columns' => parent_columns.map(&:to_s),
          }
        )
      end

      def build_windows
        seen_nights = {}
        seen_ids = {}

        @data['windows'].map do |raw|
          raise ManifestError, 'window must be a mapping' unless raw.is_a?(Hash)

          %w[id night verification_slots sign_off_items authorizations].each do |key|
            raise ManifestError, "window is missing `#{key}`" unless raw.key?(key)
          end

          id = raw['id'].to_s
          raise ManifestError, "duplicate window id `#{id}`" if seen_ids[id]

          seen_ids[id] = true
          night = parse_date(raw['night'], "window `#{id}` night")
          raise ManifestError, "duplicate window night #{night}" if seen_nights[night]

          seen_nights[night] = true
          slots = integer(raw['verification_slots'], "window `#{id}` verification_slots")
          sign_off = integer(raw['sign_off_items'], "window `#{id}` sign_off_items")
          raise ManifestError, "window `#{id}` verification_slots must be positive" unless slots.positive?
          raise ManifestError, "window `#{id}` sign_off_items must be positive" unless sign_off.positive?
          raise ManifestError, "window `#{id}` authorizations must be a non-empty array" unless raw['authorizations'].is_a?(Array) && !raw['authorizations'].empty?

          authorizations = raw['authorizations'].map do |auth_raw|
            build_authorization(auth_raw, id, night)
          end

          Window.new(id: id, night: night, verification_slots: slots,
                     sign_off_items: sign_off, authorizations: authorizations)
        end
      end

      def build_authorization(raw, window_id, night)
        raise ManifestError, "authorization in window `#{window_id}` must be a mapping" unless raw.is_a?(Hash)
        %w[id actions].each do |key|
          raise ManifestError, "authorization in window `#{window_id}` is missing `#{key}`" unless raw[key]
        end

        actions = Array(raw['actions']).map(&:to_s)
        raise ManifestError, "authorization `#{raw['id']}` has no actions" if actions.empty?

        unknown = actions - ACTIONS
        raise ManifestError, "authorization `#{raw['id']}` has unknown actions: #{unknown.join(', ')}" unless unknown.empty?

        if actions.include?('retire')
          raise ManifestError, "authorization `#{raw['id']}` mixes retire with other actions" unless actions == ['retire']
          raise ManifestError, "retire authorization `#{raw['id']}` requires `parent`" unless raw['parent']

          Authorization.new(id: raw['id'].to_s, window_id: window_id, night: night,
                            parent: raw['parent'].to_s, actions: actions)
        else
          raise ManifestError, "authorization `#{raw['id']}` requires `table`" unless raw['table']

          Authorization.new(id: raw['id'].to_s, window_id: window_id, night: night,
                            table: raw['table'].to_s, parent: raw['parent']&.to_s, actions: actions)
        end
      end

      def check_references!
        raise ManifestError, 'final_night must match a declared window' unless @windows.any? { |window| window.night == @final_night }

        old_parents = @tables.values.map(&:old_parent)
        new_parents = @tables.values.map(&:new_parent)

        authorizations.each do |authorization|
          if authorization.retire?
            raise ManifestError, "retire authorization `#{authorization.id}` names unknown parent `#{authorization.parent}`" unless old_parents.include?(authorization.parent)
          else
            raise ManifestError, "authorization `#{authorization.id}` names unknown table `#{authorization.table}`" unless @tables.key?(authorization.table)
            if authorization.parent && !new_parents.include?(authorization.parent) && !old_parents.include?(authorization.parent)
              raise ManifestError, "authorization `#{authorization.id}` names undeclared parent `#{authorization.parent}`"
            end
          end
        end

        raise ManifestError, 'retirement.not_before must not be earlier than final_night' if @retirement_not_before < @final_night

        @tables.each_value do |table|
          next unless table.policy == 'final_night_only'

          final_window = @windows.find { |window| window.night == @final_night }
          next if final_window&.authorization_for(table.name, 'handover')

          raise ManifestError, "table `#{table.name}` is final-night-only but no final-night handover authorization exists"
        end
      end

      def parse_date(value, label)
        case value
        when Date then value
        when Time then value.to_date
        when String
          Date.parse(value)
        else
          raise ManifestError, "`#{label}` must be a date: #{value.inspect}"
        end
      rescue ArgumentError
        raise ManifestError, "`#{label}` is not a valid date: #{value.inspect}"
      end

      def integer(value, label)
        return value if value.is_a?(Integer)

        raise ManifestError, "`#{label}` must be an integer: #{value.inspect}"
      end

      def keys_to_s(value)
        case value
        when Hash
          value.each_with_object({}) { |(key, item), hash| hash[key.to_s] = keys_to_s(item) }
        when Array
          value.map { |item| keys_to_s(item) }
        else
          value
        end
      end
    end
  end
end
