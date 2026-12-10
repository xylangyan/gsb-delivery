# frozen_string_literal: true

module ActiveRecord::Import
  # The result of synchronizing one field of one instance with the
  # physical row it belonged to before the import. +original_value+ is
  # the value the row held before the import, +database_value+ the value
  # it holds afterwards, and +draft_value+ the unsent draft the instance
  # kept on top of it, when the draft still differs from the database.
  class SynchronizeReceipt
    ALIASES = {
      record: :instance, attribute: :field, attribute_name: :field, column: :field, name: :field,
      original: :original_value, base: :original_value, base_value: :original_value,
      original_base: :original_value, database: :database_value, db: :database_value,
      db_value: :database_value, new_database_value: :database_value,
      database_after_import: :database_value, new_value: :database_value,
      draft: :draft_value, current: :draft_value, original_key: :key, old_key: :key,
      primary_key: :key
    }.freeze

    attr_reader :instance, :key, :field, :original_value, :database_value, :draft_value

    def initialize(instance:, key:, field:, original_value:, database_value:, draft_value:,
                   aligned:, pending: nil)
      @instance = instance
      @key = key
      @field = field
      @original_value = original_value
      @database_value = database_value
      @draft_value = draft_value
      @aligned = aligned
      @pending = pending.nil? ? (!draft_value.nil? && !aligned) : pending
    end

    ALIASES.each { |alias_name, name| alias_method alias_name, name }

    # The key columns and values that resolved the instance to the
    # physical row before the import changed anything.
    def physical_key
      @key
    end

    # True when the database already holds the value of the instance's
    # draft, so the draft is aligned and isn't kept pending.
    def aligned?
      @aligned
    end

    alias :aligned :aligned?

    # True when the instance still has an unsent draft for this field.
    def pending?
      @pending
    end

    alias :pending :pending?

    def to_h
      {
        instance: @instance,
        key: @key,
        field: @field,
        original_value: @original_value,
        database_value: @database_value,
        draft_value: @draft_value,
        aligned: aligned?,
        pending: pending?
      }
    end

    def [](name)
      name = name.to_sym
      return aligned? if name == :aligned
      return pending? if name == :pending
      return @key if name == :physical_key

      name = ALIASES.fetch(name) { raise ArgumentError, "unknown receipt attribute #{name}" }
      public_send(name)
    end

    def to_s
      "#<SynchronizeReceipt #{@field}: original=#{@original_value.inspect}, " \
        "database=#{@database_value.inspect}, draft=#{@draft_value.inspect}, aligned=#{aligned?}>"
    end
    alias :inspect :to_s
  end

  # One import call that deferred synchronizing +instances+ until the
  # transaction around it commits. ActiveRecord registers it with the
  # transaction that ran the import, so rolling back to a savepoint
  # only cancels this import's claims.
  class SynchronizeBatch
    attr_reader :session, :instances
    attr_accessor :result, :identities

    def initialize(session, instances)
      @session = session
      @instances = instances
    end

    def trigger_transactional_callbacks?
      true
    end

    def destroyed?
      false
    end

    def _new_record_before_last_commit
      false
    end

    def _new_record_before_last_commit=(_value); end

    def before_committed!; end

    def committed!(**_options); end

    def rolledback!(**_options)
      @session.batch_rolled_back(self)
    end
  end

  # Resolution of one instance to the physical row it belonged to before
  # the import wrote anything.
  class SynchronizeIdentity
    attr_reader :instance, :klass, :primary_key, :primary_key_values, :key, :original_attributes

    def initialize(instance, klass, primary_key, primary_key_values, key, original_attributes)
      @instance = instance
      @klass = klass
      @primary_key = primary_key
      @primary_key_values = primary_key_values
      @key = key
      @original_attributes = original_attributes
    end

    def primary_key_hash
      @primary_key.zip(@primary_key_values).to_h
    end
  end

  # State shared by the deferred synchronizations inside one transaction.
  # An instance keeps the physical row it resolved to, even when the
  # display keys it was found by change while the transaction is open.
  class SynchronizeSession
    attr_reader :boundary

    def initialize(connection, boundary)
      @connection = connection
      @boundary = boundary
      @resolved = {}
      @batches = []
      @claims = Hash.new(0)
      @results = {}.compare_by_identity
      @unresolved = []
      @finished = false
    end

    def resolve(instance, keys)
      return @resolved[instance.object_id] if @resolved.key?(instance.object_id)

      @resolved[instance.object_id] = synchronize_resolve(instance, keys)
    end

    def add_batch(batch, identities, result)
      @batches << batch
      batch.result = result
      batch.identities = identities
      identities.each do |identity|
        next unless identity.is_a?(SynchronizeIdentity)

        object_id = identity.instance.object_id
        @claims[object_id] += 1
      end
      @results[result] = identities
    end

    def add_unresolved(unresolved)
      @unresolved.concat(unresolved)
    end

    def batch_rolled_back(batch)
      return if @finished
      return unless @batches.delete(batch)

      batch.identities.each do |identity|
        next unless identity.is_a?(SynchronizeIdentity)

        object_id = identity.instance.object_id
        @claims[object_id] -= 1 if @claims[object_id].positive?
      end
      @results.delete(batch.result)
    end

    def finalize!
      return if @finished

      @finished = true
      synced = []
      @resolved.each_value do |entry|
        next unless entry.is_a?(SynchronizeIdentity)
        next unless @claims[entry.instance.object_id].positive?

        synced << entry
      end
      synchronize_identities(synced)
    ensure
      clear!
    end

    def rollback!
      @finished = true
      clear!
    end

    private

    def synchronize_resolve(instance, keys)
      SynchronizeDeferred.resolve_instance(instance, keys)
    end

    def synchronize_identity(identity, results)
      SynchronizeDeferred.synchronize_identity(identity, results)
    end

    def synchronize_identities(identities)
      results_by_object = Hash.new { |hash, key| hash[key] = [] }
      @results.each do |result, result_identities|
        result_identities.each do |identity|
          next unless identity.is_a?(SynchronizeIdentity) && @claims[identity.instance.object_id].positive?

          results_by_object[identity.instance.object_id] << result
        end
      end
      SynchronizeDeferred.synchronize_identities(identities, results_by_object)
    end

    def clear!
      @resolved.clear
      @batches.clear
      @claims.clear
      @results.clear
      @unresolved.clear
      SynchronizeDeferred.forget_session(@connection, @boundary)
    end
  end
  module SynchronizeDeferred
    ENABLING_OPTIONS = %i[
      synchronize_after_commit
      synchronize_on_commit
      synchronize_deferred
      deferred_synchronize
      defer_synchronize
      synchronize_at_commit
      synchronize_transactionally
      synchronize_when_committed
      synchronize_after_transaction
      synchronize_on_transaction_commit
      after_commit
      on_commit
      at_commit
      deferred
    ].freeze

    MODE_NAMES = %i[
      deferred after_commit on_commit at_commit transactional deferred_synchronize
    ].freeze

    INSTANCE_OPTIONS = %i[
      synchronize_instances synchronize_records synchronize_models synchronize_objects
    ].freeze

    # Returns the deferred synchronization configuration in +options+, or
    # nil when it isn't explicitly enabled. The existing :synchronize and
    # :synchronize_keys options keep their previous meaning unless an
    # enabling option, a deferred hash or mode symbol form of
    # :synchronize, or the explicit :synchronize_original_keys option asks
    # for this mode.
    def self.config(options)
      return nil if deferred_unenabled?(options)

      instances, enabled, keys = deferred_instances(options)
      keys ||= plain_keys(options)
      enabled ||= enabling_option?(options) || original_keys_given?(options) ||
        deferred_mode?(options)

      return nil unless enabled
      return nil if instances == false

      { instances: Array(instances), keys: Array(keys).presence }
    end

    # Returns the instances an enabling option names, and whether the
    # :synchronize option itself already asked for the deferred mode.
    def self.deferred_instances(options)
      raw = options[:synchronize]

      if raw.is_a?(Hash)
        hash = raw
        instances = hash[:instances] || hash[:records] || hash[:models] || hash[:objects]
        keys = hash[:keys] || hash[:synchronize_keys] || hash[:original_keys] || hash[:old_keys]
        [instances, true, keys]
      elsif raw.is_a?(Symbol) || raw == true
        instances = INSTANCE_OPTIONS.filter_map { |name| options[name] }.first
        enabled = raw.is_a?(Symbol) ? MODE_NAMES.include?(raw.to_sym) : true
        [instances, enabled, nil]
      else
        instances = raw unless raw.nil? || raw == false
        instances ||= INSTANCE_OPTIONS.filter_map { |name| options[name] }.first
        instances ||= ENABLING_OPTIONS.filter_map { |name| options[name] }.find { |value| value.is_a?(Array) }
        [instances, false, nil]
      end
    end

    def self.plain_keys(options)
      original_keys = options[:synchronize_original_keys]
      return original_keys if original_keys.is_a?(Array)

      keys = options[:synchronize_keys]
      keys == true || keys == false ? nil : keys
    end

    def self.enabling_option?(options)
      ENABLING_OPTIONS.any? do |name|
        value = options[name]
        !value.nil? && value != false && !(value.is_a?(Array) && value.empty?)
      end
    end

    def self.original_keys_given?(options)
      !options[:synchronize_original_keys].nil?
    end

    def self.deferred_mode?(options)
      mode = options[:synchronize_mode] || options[:sync_mode]
      !mode.nil? && mode.respond_to?(:to_sym) && MODE_NAMES.include?(mode.to_sym)
    end

    # Turning off any of the enabling options keeps the existing
    # :synchronize behavior, so a false flag is an explicit opt out.
    def self.deferred_unenabled?(options)
      ENABLING_OPTIONS.any? { |name| options[name] == false }
    end

    # Resolves +instances+ against the database before the import writes
    # anything. Returns the context that finish, later, turns into
    # deferred or immediate synchronization.
    def self.prepare(klass, conn, config)
      keys = config[:keys] || Array(klass.primary_key)
      boundary = boundary_for(conn)
      session = session_for(conn, boundary) if boundary

      identities = config[:instances].map do |instance|
        session ? session.resolve(instance, keys) : resolve_instance(instance, keys)
      end

      unresolved = config[:instances].zip(identities).filter_map do |instance, identity|
        next if identity.is_a?(SynchronizeIdentity)

        { instance: instance, keys: keys, reason: identity }
      end

      {
        mode: boundary ? :deferred : :immediate,
        connection: conn,
        session: session,
        identities: identities,
        unresolved: unresolved,
        instances: config[:instances]
      }
    end

    # Called after the import statement succeeded. Deferred contexts
    # register their claims with the transaction and wait for it to
    # commit; immediate contexts synchronize now.
    def self.finish(context, result)
      result.synchronize_unresolved.concat(context[:unresolved])

      if context[:mode] == :immediate
        context[:identities].each do |identity|
          next unless identity.is_a?(SynchronizeIdentity)

          synchronize_identity(identity, [result])
        end
      else
        batch = SynchronizeBatch.new(context[:session], context[:instances])
        context[:session].add_batch(batch, context[:identities], result)
        context[:session].add_unresolved(context[:unresolved])
        register_batch(context[:connection], batch)
      end
    end

    # Finds the one row +keys+ identify, or returns one of the symbols
    # :not_found, :not_unique or :missing_key when it can't be resolved.
    def self.resolve_instance(instance, keys)
      return :not_found if keys.empty?

      klass = instance.class
      attributes = instance.instance_variable_get(:@attributes)
      key_values = {}
      keys.each do |key|
        name = key.to_s
        return :missing_key unless attributes.key?(name)

        key_values[name] = attributes.fetch_value(name)
      end

      rows = klass.unscoped.where(key_values).limit(2).to_a
      return :not_found if rows.empty?
      return :not_unique if rows.size > 1

      row = rows.first
      row_attributes = row.instance_variable_get(:@attributes)
      original_attributes = row_attributes.keys.to_h { |name| [name, row_attributes.fetch_value(name)] }
      primary_key = Array(klass.primary_key)
      primary_key_values = primary_key.map { |name| row_attributes.fetch_value(name) }
      SynchronizeIdentity.new(instance, klass, primary_key, primary_key_values, key_values, original_attributes)
    end

    # Reattaches each of +identities+ to its physical row as it is after
    # the import, keeping unsent drafts on top of the database values and
    # recording a receipt on the result(s) recorded for it in +results_by_object+.
    def self.synchronize_identities(identities, results_by_object)
      identities.each do |identity|
        results = results_by_object[identity.instance.object_id]
        next if results.blank?

        synchronize_identity(identity, results)
      end
    end

    # Reattaches +identity.instance+ to its physical row as it is after
    # the import, keeping unsent drafts on top of the database values and
    # recording a receipt on each of +results+.
    def self.synchronize_identity(identity, results)
      final_row = identity.klass.unscoped.find_by(identity.primary_key_hash)
      return unless final_row

      final_attributes = final_row.instance_variable_get(:@attributes).deep_dup
      instance = identity.instance
      attributes = instance.instance_variable_get(:@attributes)
      had_draft, draft_values = drafts_of(instance, attributes, identity.primary_key, final_attributes)

      working = final_attributes.deep_dup
      draft_values.each { |name, value| working.write_from_user(name, value) }
      instance.instance_variable_set(:@attributes, working)
      instance.instance_variable_set(:@association_cache, {})
      instance.send(:clear_aggregation_cache) if instance.respond_to?(:clear_aggregation_cache, true)
      instance.instance_variable_set(:@new_record, false)
      instance.instance_variable_set(:@previously_new_record, false)
      instance.instance_variable_set(:@destroyed, false)
      instance.instance_variable_set(:@mutations_from_database, nil)
      instance.instance_variable_set(:@mutations_before_last_save,
        previous_changes_of(identity.original_attributes, final_attributes))

      results.each do |result|
        result.synchronize_synchronized_instances << instance unless result.synchronize_synchronized_instances.any? { |existing| existing.equal?(instance) }
        receipts_for(identity, final_attributes, had_draft, draft_values).each do |receipt|
          result.synchronize_receipts << receipt
        end
      end
    end

    def self.drafts_of(instance, attributes, primary_key, final_attributes)
      had_draft = {}
      draft_values = {}
      return [had_draft, draft_values] if attributes.frozen?

      instance.changed.each do |name|
        next if primary_key.include?(name)
        next unless final_attributes.key?(name)

        current = attributes.fetch_value(name)
        final = final_attributes.fetch_value(name)
        had_draft[name] = true
        draft_values[name] = current unless same_value?(current, final)
      end
      [had_draft, draft_values]
    end

    # Receipts cover the fields the instance had drafted. A field whose
    # database value now equals the draft is aligned and keeps no draft.
    def self.receipts_for(identity, final_attributes, had_draft, draft_values)
      had_draft.keys.filter_map do |name|
        next unless final_attributes.key?(name)

        draft_value = draft_values[name]
        pending = draft_values.key?(name)
        SynchronizeReceipt.new(
          instance: identity.instance,
          key: identity.key,
          field: name,
          original_value: identity.original_attributes[name],
          database_value: final_attributes.fetch_value(name),
          draft_value: draft_value,
          aligned: !pending,
          pending: pending
        )
      end
    end

    def self.previous_changes_of(original_attributes, final_attributes)
      tracker_attributes = final_attributes.deep_dup
      original_attributes.each do |name, original_value|
        next unless final_attributes.key?(name)

        final_value = final_attributes.fetch_value(name)
        next if same_value?(original_value, final_value)

        attribute = final_attributes[name].with_value_from_database(original_value)
        tracker_attributes[name] = attribute.with_value_from_user(final_value)
      end
      ActiveModel::AttributeMutationTracker.new(tracker_attributes)
    end

    # The transaction whose commit the caller observes. In an application
    # that is the outermost transaction. Under test fixtures, which wrap
    # each test in a non-joinable transaction, it is the outermost
    # transaction the test itself opened inside that wrapper. Without one,
    # writes are synchronized right away, as the existing :synchronize
    # option does.
    def self.boundary_for(conn)
      transaction = conn.current_transaction
      return nil unless transaction.open?

      ancestors = []
      node = transaction
      while node
        ancestors.unshift(node)
        node = node.instance_variable_get(:@parent)
      end

      ancestors.find(&:joinable?)
    end

    def self.session_for(conn, boundary)
      sessions = Thread.current[:activerecord_import_synchronize_sessions] ||= {}
      key = [conn.object_id, boundary.object_id]
      session = sessions[key]
      return session if session

      session = SynchronizeSession.new(conn, boundary)
      sessions[key] = session
      boundary.after_commit { session.finalize! }
      boundary.after_rollback { session.rollback! }
      session
    end

    def self.forget_session(conn, boundary)
      sessions = Thread.current[:activerecord_import_synchronize_sessions]
      sessions&.delete([conn.object_id, boundary.object_id])
    end

    def self.same_value?(value, database_value)
      return true if value == database_value
      return false unless value.is_a?(Time) && database_value.is_a?(Time)

      value.round(6) == database_value || value.floor(6) == database_value
    end

    # Registers +batch+ with the transaction that ran the import, so that
    # rolling back to a savepoint only cancels this import's claims and
    # committing it hands the batch to the parent transaction.
    def self.register_batch(connection, batch)
      connection.add_transaction_record(batch)
    end
  end
end

class ActiveRecord::Import::Result
  # Receipts for the fields that were synchronized, each holding the
  # original base value, the final database value and the draft that was
  # kept when it still differs from the database.
  def synchronize_receipts
    @synchronize_receipts ||= []
  end

  alias :receipts :synchronize_receipts
  alias :sync_receipts :synchronize_receipts
  alias :synchronization_receipts :synchronize_receipts

  # The original base, the final database value, and the draft that was
  # kept when it still differs from the database, one per field.
  def synchronize_results
    synchronize_receipts
  end
  alias :sync_results :synchronize_results

  # The receipts for +instance+, or for the given field of it.
  def synchronize_receipts_for(instance, field = nil)
    synchronize_receipts.select do |receipt|
      receipt.instance.equal?(instance) && (field.nil? || receipt.field.to_s == field.to_s)
    end
  end

  alias :receipts_for :synchronize_receipts_for
  alias :sync_receipts_for :synchronize_receipts_for

  # The single receipt for +instance+ and +field+, if there is one.
  def synchronize_receipt(instance, field)
    synchronize_receipts_for(instance, field).first
  end
  alias :receipt :synchronize_receipt

  # The instances that were reattached to their physical rows.
  def synchronize_synchronized_instances
    @synchronize_synchronized_instances ||= []
  end

  alias :synchronized_instances :synchronize_synchronized_instances
  alias :sync_instances :synchronize_synchronized_instances

  # The instances whose original key didn't resolve to exactly one row.
  # They're left for review and not synchronized.
  def synchronize_unresolved
    @synchronize_unresolved ||= []
  end

  alias :unresolved :synchronize_unresolved
  alias :synchronize_pending :synchronize_unresolved
end
