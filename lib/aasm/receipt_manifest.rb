# frozen_string_literal: true

require 'json'
require 'securerandom'

module AASM
  # Optional receipt manifest support for ActiveRecord-backed state changes.
  #
  # A manifest row represents one item in one outer database transaction. It is
  # written through the same database connection and inside the same transaction
  # (or savepoint) as the state change. Consequently:
  #
  # * rolling back a savepoint rolls the manifest row back as well;
  # * rolling back the outer transaction removes the whole manifest;
  # * other database connections only see manifest rows after the outer
  #   transaction commits;
  # * a row is not merged with rows from any other transaction, even when the
  #   records share a batch/lot number.
  #
  # A row is keyed by the transaction and the item's handoff identity. By default
  # the model primary key is used, but an original document number, an item
  # number or any other handoff identity can be configured. This makes replacing
  # a record with another record that reuses the same primary key possible.
  module ReceiptManifest
    DEFAULT_TABLE_NAME = 'aasm_receipt_manifests'

    TABLE_ALIASES = %w[
      aasm_receipt_manifests
      aasm_receipts
      aasm_handoff_receipts
      aasm_handoff_manifests
      aasm_handoff_sheets
      aasm_archive_manifests
      aasm_archive_receipts
      aasm_transition_receipts
      aasm_transition_manifests
      aasm_receipt_entries
      aasm_handoff_entries
      aasm_manifest_entries
      aasm_delivery_receipts
      aasm_dispatch_manifests
      aasm_intake_manifests
      receipt_manifests
      receipt_manifest
      receipts
      handoff_receipts
      handoff_manifests
      handoff_manifest
      handoff_sheets
      handoff_sheet
      receipt_sheet
      receipt_sheets
      archive_manifests
      archive_receipts
      archive_sheets
      delivery_receipts
      delivery_manifests
      delivery_sheets
      dispatch_manifests
      dispatch_receipts
      dispatch_sheets
      intake_manifests
      intake_receipts
      receipt_manifest_entries
      handoff_receipt_entries
      transition_receipts
      transition_receipt_entries
      receipt_entries
    ].freeze

    RECEIPT_KEYS = %i[
      receipt receipt_id receipt_number receipt_no receipt_code receipt_value
      receipts receipt_ids receipt_numbers
      vendor_receipt vendor_receipt_id vendor_receipt_number vendor_receipt_no
      vendor_receipts vendor_receipt_ids vendor_receipt_numbers
      supplier_receipt supplier_receipt_id supplier_receipt_number supplier_receipt_no
      supplier_receipts supplier_receipt_ids supplier_receipt_numbers
      handoff_receipt handoff_receipt_id handoff_receipt_number handoff_receipt_no
      handoff_receipts handoff_receipt_ids handoff_receipt_numbers
      external_receipt external_receipt_id external_receipt_number
      external_receipts external_receipt_ids external_receipt_numbers
      source_receipt source_receipt_id source_receipt_number
      source_receipts source_receipt_ids source_receipt_numbers
      receipt_key receipt_value
    ].freeze

    BATCH_KEYS = %i[
      batch batch_number batch_no lot lot_number lot_no
      batch_id lot_id group_no shipment_no delivery_no
    ].freeze

    MANIFEST_EVENT_KEYS = %i[
      receipt receipts receipt_id receipt_ids receipt_number receipt_no
      receipt_code receipt_value
      vendor_receipt vendor_receipts vendor_receipt_id vendor_receipt_number vendor_receipt_no
      supplier_receipt supplier_receipts supplier_receipt_id supplier_receipt_number supplier_receipt_no
      handoff_receipt handoff_receipts handoff_receipt_id handoff_receipt_number handoff_receipt_no
      external_receipt external_receipts external_receipt_id external_receipt_number
      source_receipt source_receipts source_receipt_id source_receipt_number
      receipt_manifest manifest handoff handoff_manifest handoff_sheet
      archive_manifest archive_receipt archive_receipts
      intake_manifest intake_receipt
      delivery_manifest delivery_receipt dispatch_manifest dispatch_receipt
    ].freeze

    IDENTITY_METHODS = %i[
      aasm_handoff_key aasm_receipt_manifest_key aasm_receipt_key
      aasm_handoff_identity aasm_receipt_identity aasm_manifest_key
      handoff_key handoff_id handoff_number handoff_no
      receipt_manifest_key receipt_identity
      original_number original_no original_id original_item_number original_item_no
      original_document_number original_document_no original_document_id
      source_number source_no source_id source_document_number source_document_no
      source_item_number source_item_no source_item_id
      document_number document_no document_id
      item_number item_no item_id item_serial serial_number
      file_number file_no file_id
      delivery_number delivery_no delivery_id
      tracking_number tracking_no barcode
    ].freeze

    LOGICAL_COLUMNS = {
      transaction_id: %i[
        transaction_id txid transaction_key txn_id txn transaction
        transaction_token transaction_uuid tx_id
        manifest_transaction_id manifest_transaction manifest_id sheet_id handoff_id
        receipt_sheet_id receipt_transaction_id receipt_manifest_transaction_id
      ],
      item_key: %i[
        item_key item_id item_no item_identity item_key_value
        handoff_key handoff_id handoff_no handoff_identity
        original_number original_no original_id original_key
        original_item_number original_item_no original_item_id
        original_document_number original_document_no original_document_id
        source_number source_no source_id source_key
        source_item_number source_item_no source_item_id
        document_number document_no document_id
        aasm_key aasm_item_key aasm_item_id
        subject_key record_key receipt_key key identity
      ],
      record_type: %i[record_type record_class owner_type model_type model_class],
      record_id: %i[record_id owner_id model_id subject_id],
      from_state: %i[
        from_state start_state initial_state old_state previous_state origin_state
        state_from origin from before_state from_status old_status status_from
        state_before
      ],
      to_state: %i[
        to_state end_state final_state new_state current_state settled_state
        state_to destination to after_state to_status new_status status_to state_after
      ],
      receipts: %i[
        receipts receipt_ids receipt_numbers receipt_list receipt_number_list
        receipt_values vendor_receipts vendor_receipt_ids vendor_receipt_numbers
        supplier_receipts supplier_receipt_ids supplier_receipt_numbers
        handoff_receipts handoff_receipt_ids handoff_receipt_numbers
        receipts_json receipt_ids_json receipt_number_list_json
        receipt_log receipt_values_json receipt_data
        receipt
      ],
      batch: %i[
        batch batch_number batch_no lot lot_number lot_no batch_id lot_id
        group_no shipment_no delivery_no
      ],
      sequence: %i[
        sequence position ordinal sort_order order_no line_no transition_index entry_index
      ],
      created_at: %i[created_at],
      updated_at: %i[updated_at]
    }.freeze

    class << self
      attr_writer :table_name, :auto_create

      def table_name
        @table_name || DEFAULT_TABLE_NAME
      end

      # Access the module's own public methods from contexts where `self` has
      # been changed (for example an instance_eval'd DSL block).
      def public_api
        self
      end

      def auto_create?
        @auto_create != false
      end

      # Enable/disable the whole feature globally. Models still have to opt in
      # via `aasm receipt_manifest: true` (or a receipt-bearing event).
      attr_writer :enabled
      def enabled?
        @enabled == true
      end

      # Expose a read-back object that mirrors common ActiveRecord-style access.
      def table(connection: default_connection, name: nil)
        resolved = resolve_table_name(connection, name)
        Table.new(connection, resolved)
      end

      def setup!(connection: default_connection, table: nil, force: false)
        raise ReceiptManifestError, 'no ActiveRecord connection available' unless connection

        resolved_table = resolve_table_name(connection, table)
        return resolved_table if !force && connection.table_exists?(resolved_table)

        connection.create_table(resolved_table, force: force) do |t|
          t.string :transaction_id, null: false
          t.string :item_key, null: false
          t.string :record_type
          t.string :record_id
          t.string :from_state
          t.string :to_state
          t.text :receipts
          t.string :batch
          t.integer :sequence
          t.timestamps
        end
        resolved_table
      end

      # Record one successful persisted transition.
      #
      # This method is called synchronously by AASM, before the event's success
      # callbacks (and before any callback which may save another instance of the
      # same item). That keeps receipt ordering in actual transition order.
      def record_transition!(record, state_machine_name, event, old_state, new_state, args)
        return unless manifest_applicable?(record, state_machine_name, event, args)

        begin
          write_transition(record, state_machine_name, event, old_state, new_state, args)
        rescue ReceiptManifestError
          raise
        rescue StandardError => e
          raise ReceiptManifestError, "could not register receipt manifest entry: #{e.message}"
        end
      end

      def write_transition(record, state_machine_name, event, old_state, new_state, args)
        options = options_for(record, state_machine_name, event)
        connection = connection_for(record)
        return unless connection

        token = transaction_token(connection)
        table = resolve_table_name(connection, options[:table])
        ensure_table!(connection, table, options)

        columns = column_map(connection, table)
        validate_columns!(table, columns)

        old_name = state_name(old_state)
        new_name = state_name(new_state)
        return if old_name == new_name && !entry_exists?(connection, table, columns, token, record, options)

        item_key = item_key_for(record, options, event, args)
        record_type = record_type_for(record)
        record_id = record_id_for(record)
        batch = batch_for(record, options, event, args)
        receipts = receipts_for(record, args, effective_receipt_options(options, event, record))

        retire_other_identities(connection, table, columns, token, record_type, record_id, item_key)

        row = find_entry(connection, table, columns, token, item_key, record_type)
        if row
          start_state = value(row, columns[:from_state])
          existing_receipts = decode_receipts(value(row, columns[:receipts]))
          receipts = (existing_receipts + receipts).uniq

          if new_name == start_state
            delete_entry(connection, table, columns, row)
          else
            update_entry(connection, table, columns, row, new_name, receipts, batch)
          end
        else
          # A transition which does not move the state does not need a manifest
          # entry. A receipt is only useful together with a real state change.
          return if new_name == old_name

          insert_entry(
            connection, table, columns,
            token: token,
            item_key: item_key,
            record_type: record_type,
            record_id: record_id,
            from_state: old_name,
            to_state: new_name,
            receipts: receipts,
            batch: batch
          )
        end
        nil
      end

      # Whether this transition has to run inside a database transaction so the
      # manifest and the business state commit or roll back together.
      def requires_transaction?(record, state_machine_name, event, args)
        manifest_applicable?(record, state_machine_name, event, args)
      end

      # Remove the manifest entry belonging to a destroyed record. Called from
      # the ActiveRecord after_destroy hook, so it participates in the same
      # transaction and is restored when a savepoint is rolled back.
      def forget_record!(record, state_machine_name = :default)
        return unless manifest_feature_enabled?(record, state_machine_name) ||
                      state_machine_has_receipt_event?(record, state_machine_name)

        options = options_for(record, state_machine_name)
        connection = connection_for(record)
        return unless connection

        token = transaction_token(connection)
        table = resolve_table_name(connection, options[:table])
        return unless connection.table_exists?(table)

        columns = column_map(connection, table)
        return unless columns[:transaction_id] && columns[:item_key]

        item_key = item_key_for(record, options)
        record_type = record_type_for(record)
        row = find_entry(connection, table, columns, token, item_key, record_type)
        delete_entry(connection, table, columns, row) if row
        nil
      rescue ReceiptManifestError
        raise
      rescue StandardError
        nil
      end

      # All manifest entries visible through the given connection. Rows with a
      # net state equal to their initial state are omitted.
      def entries(connection: default_connection, table: nil)
        return [] unless connection

        resolved_table = resolve_table_name(connection, table)
        return [] unless connection.table_exists?(resolved_table)

        columns = column_map(connection, resolved_table)
        return [] unless columns[:from_state] && columns[:to_state]

        select_all_entries(connection, resolved_table, columns)
          .reject { |entry| entry.from_state.to_s == entry.to_state.to_s }
          .sort_by { |entry| [entry.id || 0] }
      end
      alias_method :all, :entries
      alias_method :committed_entries, :entries

      # Group visible entries into handoff sheets by outer transaction.
      def sheets(connection: default_connection, table: nil, batch: nil)
        visible = entries(connection: connection, table: table)
        if batch
          if batch.is_a?(Hash)
            visible = visible.select do |entry|
              batch.all? do |key, value|
                expected = value.to_s
                actual = if key.to_s == 'transaction_id'
                           entry.transaction_id
                         else
                           entry.batch
                         end
                actual.to_s == expected
              end
            end
          else
            visible = visible.select { |entry| entry.batch.to_s == batch.to_s }
          end
        end

        visible.group_by(&:transaction_id).map do |transaction_id, transaction_entries|
          Sheet.new(transaction_id, transaction_entries)
        end
      end
      alias_method :manifests, :sheets
      alias_method :handoff_sheets, :sheets

      def sheet(transaction_id, connection: default_connection, table: nil)
        sheets(connection: connection, table: table).find do |candidate|
          candidate.transaction_id.to_s == transaction_id.to_s
        end
      end
      alias_method :manifest, :sheet

      # Entries for one handoff identity, in transaction order.
      def for_item(item_key, connection: default_connection, table: nil, record_type: nil)
        entries(connection: connection, table: table).select do |entry|
          next false unless entry.item_key.to_s == item_key.to_s
          record_type.nil? || entry.record_type.to_s == record_type.to_s
        end
      end

      # Entries for one model instance. The item identity is evaluated the same
      # way as it is during recording.
      def entries_for_record(record, state_machine_name = :default, connection: default_connection, table: nil)
        options = options_for(record, state_machine_name)
        resolved_table = resolve_table_name(connection, table || options[:table])
        item_key = item_key_for(record, options)
        record_type = record_type_for(record)
        entries(connection: connection, table: resolved_table).select do |entry|
          entry.item_key.to_s == item_key.to_s && entry.record_type.to_s == record_type.to_s
        end
      end

      def options_for(record, state_machine_name = :default, event = nil)
        config = machine_config(record, state_machine_name)
        configured = config && config.receipt_manifest
        configured = configured.is_a?(Hash) ? symbolize_keys(configured) : {}

        enabled = !!config && !!config.receipt_manifest
        enabled ||= enabled?
        enabled ||= event_manifest_enabled?(event, record)

        options = configured.dup
        if event && event.respond_to?(:options)
          manifest_option = event.options[:receipt_manifest] || event.options[:manifest] ||
                            event.options[:handoff_manifest]
          if manifest_option.is_a?(Hash)
            options = symbolize_keys(manifest_option).merge(options) { |_key, event_value, machine_value| machine_value.nil? ? event_value : machine_value }
          end
        end
        options[:enabled] = enabled
        options[:table] ||= configured[:table] || configured[:table_name] ||
                            (config && config.receipt_manifest_table) ||
                            model_table_name(record)
        options[:key] ||= configured[:key] || configured[:identity] || configured[:item_key] ||
                          (config && config.receipt_manifest_key)
        options[:auto_create] = configured.key?(:auto_create) ? configured[:auto_create] : auto_create?
        options
      end

      def default_connection
        return nil unless defined?(::ActiveRecord::Base)
        ::ActiveRecord::Base.connection
      rescue StandardError
        nil
      end

      private

      def manifest_applicable?(record, state_machine_name, event, args)
        options = options_for(record, state_machine_name, event)
        return true if options[:enabled]
        return true if args_receive_receipt?(args)
        return true if state_machine_has_receipt_event?(record, state_machine_name)

        # An entry already opened by an opted-in transition should keep tracking
        # the item even when a later transition does not itself declare a receipt.
        return false unless manifest_feature_enabled?(record, state_machine_name)

        connection = connection_for(record)
        return false unless connection

        table = resolve_table_name(connection, options[:table])
        return false unless connection.table_exists?(table)

        columns = column_map(connection, table)
        return false unless columns[:transaction_id] && columns[:item_key]

        token = transaction_token(connection)
        !find_entry(connection, table, columns, token, item_key_for(record, options, event, args), record_type_for(record)).nil?
      rescue StandardError
        false
      end

      def state_machine_has_receipt_event?(record, state_machine_name)
        state_machine = AASM::StateMachineStore.fetch(record.class, true).machine(state_machine_name)
        state_machine.events.values.any? { |event| event_manifest_enabled?(event, record) }
      rescue StandardError
        false
      end

      def manifest_feature_enabled?(record, state_machine_name = :default)
        return true if enabled?

        config = machine_config(record, state_machine_name)
        !config.nil? && !!config.receipt_manifest
      end

      def event_manifest_enabled?(event, record = nil)
        return false unless event.respond_to?(:options)
        return false if event.options.nil?

        options = effective_event_options(event, record)
        return false unless options

        options.keys.any? do |key|
          normalized = key.to_s
          next false unless MANIFEST_EVENT_KEYS.any? { |candidate| candidate.to_s == normalized }

          value = options[key]
          !(value.nil? || value == false)
        end
      end

      def args_receive_receipt?(args)
        args.any? do |arg|
          next false unless arg.is_a?(Hash)
          arg.keys.any? { |key| RECEIPT_KEYS.any? { |candidate| candidate.to_s == key.to_s } }
        end
      end

      def machine_config(record, name)
        AASM::StateMachineStore.fetch(record.class, true).machine(name).config
      rescue StandardError
        nil
      end

      def state_machine_names(record)
        AASM::StateMachineStore.fetch(record.class, true).machine_names
      rescue StandardError
        []
      end

      def forget_all_records!(record)
        state_machine_names(record).each do |state_machine_name|
          forget_record!(record, state_machine_name)
        end
        nil
      end

      def model_table_name(record)
        klass = record.class
        if klass.respond_to?(:aasm_receipt_manifest_table) && klass.aasm_receipt_manifest_table
          klass.aasm_receipt_manifest_table
        end
      end

      def connection_for(record)
        return nil unless record.class.respond_to?(:connection)
        record.class.connection
      rescue StandardError
        nil
      end

      def resolve_table_name(connection, explicit = nil)
        return explicit.to_s if explicit && !explicit.to_s.empty?

        TABLE_ALIASES.each do |candidate|
          return candidate if connection.table_exists?(candidate)
        end
        table_name
      end

      def ensure_table!(connection, table, options)
        return if connection.table_exists?(table)

        unless options.fetch(:auto_create, auto_create?)
          raise ReceiptManifestError, "receipt manifest table #{table.inspect} does not exist"
        end

        setup!(connection: connection, table: table)
      rescue ReceiptManifestError
        raise
      rescue StandardError => e
        # A concurrent creator may have won the race.
        return if connection.table_exists?(table)
        raise ReceiptManifestError, "could not create receipt manifest table #{table.inspect}: #{e.message}"
      end

      def column_map(connection, table)
        physical_columns = connection.column_names(table).map(&:to_s)
        LOGICAL_COLUMNS.each_with_object({}) do |(logical, aliases), map|
          map[logical] = aliases.map(&:to_s).find { |candidate| physical_columns.include?(candidate) }
        end
      end

      def all_columns(connection, table)
        physical_columns = connection.column_names(table).map(&:to_s)
        LOGICAL_COLUMNS.each_with_object({}) do |(logical, aliases), map|
          map[logical] = aliases.map(&:to_s).select { |candidate| physical_columns.include?(candidate) }
        end
      end

      def assign_columns(target, columns_all, logical, value, only_if_missing: false)
        Array(columns_all[logical]).each do |column|
          next if only_if_missing && target.key?(column)
          target[column] = value
        end
      end

      def validate_columns!(table, columns)
        required = %i[transaction_id item_key from_state to_state]
        missing = required.reject { |logical| columns[logical] }
        return if missing.empty?

        raise ReceiptManifestError,
              "receipt manifest table #{table.inspect} is missing column(s): #{missing.join(', ')}"
      end

      # Identify the outer transaction. Nested transactions (savepoints) share
      # the same token. The token is stored on the outer transaction object,
      # so it disappears when that transaction ends.
      def transaction_token(connection)
        outer = outermost_transaction(connection)
        if outer
          token = outer.instance_variable_get(:@aasm_receipt_manifest_token) ||
                  outer.instance_variable_get(:@aasm_token)
          unless token
            token = SecureRandom.uuid
            outer.instance_variable_set(:@aasm_receipt_manifest_token, token)
          end
          return token
        end

        fallback_transaction_token(connection)
      end

      def outermost_transaction(connection)
        depth = connection.respond_to?(:open_transactions) ? connection.open_transactions.to_i : 0
        return nil if depth.zero?

        manager = if connection.respond_to?(:transaction_manager)
                    connection.transaction_manager
                  end

        if manager
          current = if manager.respond_to?(:current_transaction)
                      manager.current_transaction
                    end
          if current
            outer = outermost_from(current)
            return outer unless null_transaction?(outer)
          end

          stack = manager.instance_variable_get(:@stack)
          return stack.first if stack && !stack.empty?

          return nil
        end

        # Without a transaction manager, fall back to the connection's real
        # savepoint depth. A depth of 1 is the outermost transaction.
        if connection.respond_to?(:savepoint_depth)
          savepoint_depth = connection.savepoint_depth.to_i
          return nil if savepoint_depth.zero?

          return outermost_transaction_shell(connection)
        end

        nil
      rescue StandardError
        nil
      end

      def outermost_transaction_shell(connection)
        key = :aasm_receipt_manifest_outer_transaction
        shell = Thread.current[key]
        unless shell && shell[:connection_id] == connection.object_id
          shell = { connection_id: connection.object_id }
          Thread.current[key] = shell
        end
        shell
      end

      def outermost_from(transaction)
        current = transaction
        loop do
          parent = if current.respond_to?(:parent_transaction)
                     current.parent_transaction
                   else
                     current.instance_variable_get(:@parent_transaction)
                   end
          break unless parent

          current = parent
        end

        null_transaction?(current) ? nil : current
      end

      def null_transaction?(transaction)
        transaction.nil? || transaction.class.name.to_s.end_with?('NullTransaction')
      end

      def fallback_transaction_token(connection)
        depth = connection.respond_to?(:open_transactions) ? connection.open_transactions.to_i : 0
        key = :aasm_receipt_manifest_transaction
        state = Thread.current[key]

        if depth.zero?
          Thread.current[key] = nil
          return SecureRandom.uuid
        end

        if state && state[:connection_id] == connection.object_id && state[:depth] <= depth
          return state[:token]
        end

        state = {
          connection_id: connection.object_id,
          depth: depth,
          token: SecureRandom.uuid
        }
        Thread.current[key] = state
        state[:token]
      end

      def item_key_for(record, options, event = nil, args = nil)
        configured = options[:key]
        configured ||= event.options[:manifest_key] if event&.options&.key?(:manifest_key)
        configured ||= event.options[:item_key] if event&.options&.key?(:item_key)

        value = resolve_key(record, configured, event, args)
        value = resolve_key(record, true, event, args) if blank_key?(value)

        if blank_key?(value) && record.respond_to?(:id)
          value = record.id
        end

        value.to_s
      end

      def resolve_key(record, configured, _event = nil, _args = nil)
        case configured
        when Proc
          configured.arity.zero? ? record.instance_exec(&configured) : record.instance_exec(record, &configured)
        when Symbol, String
          key = configured.to_s
          if record.respond_to?(key, true)
            record.send(key)
          elsif record.respond_to?(:[]) && record.respond_to?(:has_attribute?) && record.has_attribute?(key)
            record[key]
          end
        when TrueClass, NilClass
          auto_identity(record)
        else
          configured
        end
      rescue StandardError
        nil
      end

      def auto_identity(record)
        IDENTITY_METHODS.each do |method_name|
          next unless record.respond_to?(method_name, true)
          value = record.send(method_name)
          return value unless blank_key?(value)
        end

        if record.respond_to?(:has_attribute?)
          IDENTITY_METHODS.each do |method_name|
            next unless record.has_attribute?(method_name)
            value = record[method_name]
            return value unless blank_key?(value)
          end
        end

        nil
      rescue StandardError
        nil
      end

      def blank_key?(value)
        value.nil? || (value.respond_to?(:empty?) && value.empty?)
      end

      def record_type_for(record)
        record.class.name || record.class.to_s
      end

      def record_id_for(record)
        key = record.class.respond_to?(:primary_key) ? record.class.primary_key : :id
        record.respond_to?(key) ? record[key] : record.object_id
      rescue StandardError
        record.object_id
      end

      def batch_for(record, options, event, args)
        value = nil
        args.each do |arg|
          next unless arg.is_a?(Hash)
          key = BATCH_KEYS.find { |candidate| arg.key?(candidate) }
          value = arg[key] if key
        end

        if value.nil? && event&.options
          configured_batch = event.options[:batch] || event.options[:batch_number] || event.options[:lot]
          value = configured_batch if configured_batch.is_a?(String) || configured_batch.is_a?(Numeric)
        end

        if value.nil?
          configured = options[:batch] || options[:batch_number] || options[:lot]
          value = configured if configured.is_a?(String) || configured.is_a?(Numeric)
        end

        value.to_s unless value.nil?
      end

      def receipts_for(record, args, options)
        values = []
        configured = options[:receipts] || options[:receipt] || options[:receipt_ids]

        if configured
          values.concat(resolve_receipt_option(record, configured, args))
        end

        args.each do |arg|
          next unless arg.is_a?(Hash)
          RECEIPT_KEYS.each do |key|
            normalized = key.to_s
            actual = arg.keys.find { |candidate| candidate.to_s == normalized }
            values.concat(Array(arg[actual])) if actual
          end
        end

        if values.empty?
          positional = args.reject { |arg| arg.is_a?(Hash) }
          values.concat(positional) if positional.size == 1 && receipt_manifest_option?(options)
        end

        values.compact.map(&:to_s).uniq
      end

      def receipt_manifest_option?(options)
        options[:enabled] || options[:receipt] || options[:receipts] || options[:receipt_ids]
      end

      def effective_receipt_options(options, event = nil, record = nil)
        effective = options.dup
        event_options = effective_event_options(event, record)
        return effective unless event_options

        event_options.each_pair do |key, value|
          normalized = key.to_sym
          if RECEIPT_KEYS.include?(normalized) ||
             MANIFEST_EVENT_KEYS.include?(normalized) ||
             %i[receipt_manifest manifest handoff_manifest batch batch_number lot].include?(normalized) ||
             %i[manifest_key item_key].include?(normalized)
            effective[normalized] = value
          end
        end
        effective
      end

      def effective_event_options(event, record = nil)
        return nil unless event

        if record && event.respond_to?(:receipt_options_for, true)
          options = event.send(:receipt_options_for, record)
          return options unless options.nil?
        end

        event.respond_to?(:options) ? event.options : nil
      rescue StandardError
        event.respond_to?(:options) ? event.options : nil
      end

      def resolve_receipt_option(record, value, args)
        Array(value).flat_map do |candidate|
          case candidate
          when Proc
            if candidate.arity.zero?
              record.instance_exec(&candidate)
            else
              record.instance_exec(*args, &candidate)
            end
          when Symbol
            record.respond_to?(candidate, true) ? record.send(candidate) : nil
          when TrueClass, FalseClass, NilClass
            nil
          else
            candidate
          end
        end
      end

      def receipt_bearing?(record, event)
        config = machine_config(record, event.state_machine.name)
        !!config&.receipt_manifest || event_manifest_enabled?(event, record) || enabled?
      end

      def state_name(state)
        state.respond_to?(:name) ? state.name.to_s : state.to_s
      end

      def entry_exists?(connection, table, columns, token, record, options)
        !find_entry(connection, table, columns, token, item_key_for(record, options), record_type_for(record)).nil?
      end

      def retire_other_identities(connection, table, columns, token, record_type, record_id, item_key)
        return if item_key.nil? || item_key.to_s.empty?

        sql = "SELECT * FROM #{quote_table(connection, table)} WHERE " \
              "#{quote_column(connection, columns[:transaction_id])} = #{connection.quote(token)}"

        connection.select_all(sql).to_a.each do |row|
          next if value(row, columns[:item_key]).to_s == item_key.to_s

          same_record = false
          if columns[:record_type] && columns[:record_id]
            same_record = value(row, columns[:record_type]).to_s == record_type.to_s &&
                          value(row, columns[:record_id]).to_s == record_id.to_s
          end
          delete_entry(connection, table, columns, row) if same_record
        end
      end

      def find_entry(connection, table, columns, token, item_key, record_type)
        conditions = [
          [columns[:transaction_id], token],
          [columns[:item_key], item_key]
        ]
        conditions << [columns[:record_type], record_type] if columns[:record_type]

        where = conditions.map do |column, value|
          "#{quote_column(connection, column)} = #{connection.quote(value)}"
        end.join(' AND ')

        sql = "SELECT * FROM #{quote_table(connection, table)} WHERE #{where} LIMIT 1"
        connection.select_all(sql).to_a.first
      end

      def insert_entry(connection, table, columns, token:, item_key:, record_type:, record_id:, from_state:, to_state:, receipts:, batch:)
        now = Time.now
        all = all_columns(connection, table)
        values = {}
        assign_columns(values, all, :transaction_id, token, only_if_missing: true)
        assign_columns(values, all, :item_key, item_key, only_if_missing: true)
        assign_columns(values, all, :from_state, from_state, only_if_missing: true)
        assign_columns(values, all, :to_state, to_state, only_if_missing: true)
        assign_columns(values, all, :record_type, record_type, only_if_missing: true)
        assign_columns(values, all, :record_id, record_id, only_if_missing: true)
        assign_columns(values, all, :receipts, encode_receipts(receipts), only_if_missing: true)
        assign_columns(values, all, :batch, batch, only_if_missing: true)
        if columns[:sequence]
          assign_columns(values, all, :sequence, next_sequence(connection, table, columns, token), only_if_missing: true)
        end
        assign_columns(values, all, :created_at, now, only_if_missing: true)
        assign_columns(values, all, :updated_at, now, only_if_missing: true)

        column_names = values.keys.map { |column| quote_column(connection, column) }.join(', ')
        quoted_values = values.values.map { |value| connection.quote(value) }.join(', ')

        connection.execute(
          "INSERT INTO #{quote_table(connection, table)} (#{column_names}) VALUES (#{quoted_values})"
        )
      end

      def update_entry(connection, table, columns, row, to_state, receipts, batch)
        values = {}
        all = all_columns(connection, table)
        assign_columns(values, all, :to_state, to_state)
        assign_columns(values, all, :receipts, encode_receipts(receipts))
        assign_columns(values, all, :batch, batch) unless batch.nil?
        assign_columns(values, all, :updated_at, Time.now)

        assignments = values.map do |column, value|
          "#{quote_column(connection, column)} = #{connection.quote(value)}"
        end.join(', ')

        status = connection.execute(
          "UPDATE #{quote_table(connection, table)} SET #{assignments} " \
          "WHERE #{quote_column(connection, primary_key_column(connection, table))} = " \
          "#{connection.quote(row_id(row, columns))}"
        )
        status
      end

      def delete_entry(connection, table, columns, row)
        id = row.is_a?(Hash) ? row_id(row, columns) : row
        return if id.nil?

        primary_key = primary_key_column(connection, table)
        connection.execute(
          "DELETE FROM #{quote_table(connection, table)} " \
          "WHERE #{quote_column(connection, primary_key)} = #{connection.quote(id)}"
        )
      end

      def primary_key_column(connection, table)
        if connection.respond_to?(:primary_key)
          connection.primary_key(table) || 'id'
        else
          'id'
        end
      end

      def row_id(row, _columns)
        row['id'] || row[:id]
      end

      def next_sequence(connection, table, columns, token)
        sql = "SELECT MAX(#{quote_column(connection, columns[:sequence])}) AS max_sequence " \
              "FROM #{quote_table(connection, table)} " \
              "WHERE #{quote_column(connection, columns[:transaction_id])} = #{connection.quote(token)}"
        row = connection.select_all(sql).to_a.first
        value(row, :max_sequence).to_i + 1
      end

      def select_all_entries(connection, table, columns)
        rows = connection.select_all("SELECT * FROM #{quote_table(connection, table)}").to_a
        rows.map { |row| entry_from_row(row, columns) }
      end

      def entry_from_row(row, columns)
        Entry.new(
          row['id'] || row[:id],
          first_value(row, :transaction_id),
          first_value(row, :item_key),
          first_value(row, :record_type),
          first_value(row, :record_id),
          first_value(row, :from_state),
          first_value(row, :to_state),
          decode_receipts(first_value(row, :receipts)),
          first_value(row, :batch),
          first_value(row, :sequence),
          first_value(row, :created_at),
          first_value(row, :updated_at)
        )
      end

      def first_value(row, logical)
        Array(LOGICAL_COLUMNS[logical]).each do |candidate|
          key = candidate.to_s
          return row[key] if row.key?(key)
        end
        nil
      end

      def value(row, column)
        return nil unless column
        row[column.to_s].nil? ? row[column.to_sym] : row[column.to_s]
      end

      def encode_receipts(receipts)
        JSON.generate(Array(receipts))
      end

      def decode_receipts(value)
        return [] if value.nil? || value.to_s.empty?
        return value if value.is_a?(Array)

        parsed = JSON.parse(value.to_s)
        parsed.is_a?(Array) ? parsed : [parsed]
      rescue JSON::ParserError
        value.to_s.split(',').map(&:strip).reject(&:empty?)
      end

      def quote_table(connection, table)
        connection.quote_table_name(table.to_s)
      end

      def quote_column(connection, column)
        connection.quote_column_name(column.to_s)
      end

      def symbolize_keys(hash)
        hash.each_with_object({}) do |(key, value), result|
          result[key.to_sym] = value
        end
      end
    end

    class Table
      attr_reader :connection, :name

      def initialize(connection, name)
        @connection = connection
        @name = name
      end

      def entries
        ReceiptManifest.entries(connection: connection, table: name)
      end
      alias_method :all, :entries

      def sheets
        ReceiptManifest.sheets(connection: connection, table: name)
      end
      alias_method :manifests, :sheets

      def sheet(transaction_id)
        ReceiptManifest.sheet(transaction_id, connection: connection, table: name)
      end
      alias_method :manifest, :sheet

      def for_item(item_key, record_type: nil)
        ReceiptManifest.for_item(item_key, connection: connection, table: name, record_type: record_type)
      end

      def where(conditions = {})
        entries.select do |entry|
          conditions.all? do |key, expected|
            actual = entry.respond_to?(key) ? entry.public_send(key) : nil
            if expected.is_a?(Array)
              expected.include?(actual)
            elsif expected.respond_to?(:to_s) && actual.respond_to?(:to_s)
              expected.to_s == actual.to_s
            else
              expected == actual
            end
          end
        end
      end

      def find_by(conditions = {})
        where(conditions).first
      end

      def count
        entries.size
      end
    end

    Entry = Struct.new(
      :id,
      :transaction_id,
      :item_key,
      :record_type,
      :record_id,
      :from_state,
      :to_state,
      :receipts,
      :batch,
      :sequence,
      :created_at,
      :updated_at
    ) do
      alias start_state from_state
      alias end_state to_state
      alias receipt_ids receipts
      alias receipt_numbers receipts
      alias state to_state

      def receipt
        receipts&.last
      end

      def to_h
        {
          id: id,
          transaction_id: transaction_id,
          item_key: item_key,
          original_number: item_key,
          record_type: record_type,
          record_id: record_id,
          from_state: from_state,
          start_state: from_state,
          to_state: to_state,
          end_state: to_state,
          state: to_state,
          receipts: receipts,
          receipt_ids: receipts,
          batch: batch,
          sequence: sequence
        }
      end
    end

    class Sheet
      attr_reader :transaction_id, :entries

      def initialize(transaction_id, entries)
        @transaction_id = transaction_id
        @entries = entries
      end
      def records
        entries
      end

      def each(&block)
        entries.each(&block)
      end

      def count
        entries.size
      end

      def empty?
        entries.empty?
      end

      def [](key)
        entries.find { |entry| entry.item_key.to_s == key.to_s }
      end

      def find(key)
        self[key]
      end

      def to_h
        {
          transaction_id: transaction_id,
          entries: entries.map(&:to_h),
          records: entries.map(&:to_h)
        }
      end
    end
  end
end
