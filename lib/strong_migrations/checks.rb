require "digest"

# TODO better pattern
module StrongMigrations
  module Checks
    CHECK_HELPER_PREFIX = "strong_migrations_"
    CHECK_HELPER_SUFFIX = "_null"
    CHECK_HELPER_MAX_VARIANTS = 100

    private

    def check_add_check_constraint(*args)
      options = args.extract_options!
      table, expression = args

      if !new_table?(table)
        if postgresql? && options[:validate] != false
          add_options = options.merge(validate: false)
          name = options[:name] || connection.check_constraint_options(table, expression, options)[:name]
          validate_options = {name: name}

          if StrongMigrations.safe_by_default
            safe_add_check_constraint(*args, add_options, validate_options)
            throw :safe
          end

          raise_error :add_check_constraint,
            add_check_constraint_code: command_str("add_check_constraint", [table, expression, add_options]),
            validate_check_constraint_code: command_str("validate_check_constraint", [table, validate_options])
        elsif mysql? || mariadb?
          raise_error :add_check_constraint_mysql
        end
      end
    end

    def check_add_column(*args)
      options = args.extract_options!
      table, column, type = args
      default = options[:default]

      # keep track of new columns of change_column_default check
      @new_columns << [table.to_s, column.to_s]

      # adding a column with a volatile default is not safe with Postgres
      # https://www.postgresql.org/docs/current/sql-altertable.html#SQL-ALTERTABLE-NOTES
      # functions like random() and clock_timestamp() are volatile
      # functions like concat('A', 'B') are safe
      # default expressions in Postgres cannot reference other columns
      #
      # adding a column with an expression default is not safe with MySQL
      # even constant expressions like (3) are not safe
      # literals like 3 are safe
      #
      # Active Record quotes default values except for procs
      # there is also a special case for uuid columns
      # https://github.com/rails/rails/blob/v7.0.3.1/activerecord/lib/active_record/connection_adapters/postgresql/quoting.rb#L92-L93
      if !default.nil? && (!adapter.add_column_default_safe? || (volatile = (postgresql? && type.to_s == "uuid" && default.to_s.include?("()") && adapter.default_volatile?(default))))
        if options[:null] == false
          options = options.except(:null)
          append = "\n\nThen add the NOT NULL constraint in separate migrations."
        end

        raise_error :add_column_default,
          add_command: command_str("add_column", [table, column, type, options.except(:default)]),
          change_command: command_str("change_column_default", [table, column, default]),
          remove_command: command_str("remove_column", [table, column]),
          code: backfill_code(table, column, default, volatile),
          append: append,
          rewrite_blocks: adapter.rewrite_blocks,
          default_type: volatile ? "volatile" : "non-null"
      elsif default.is_a?(Proc)
        # check for Proc to match Active Record
        raise_error :add_column_default_callable,
          add_command: command_str("add_column", [table, column, type, options.except(:default)]),
          change_command: command_str("change_column_default", [table, column]),
          remove_command: command_str("remove_column", [table, column]),
          default_type: postgresql? ? "volatile" : "an expression"
      end

      if type.to_s == "json" && postgresql?
        raise_error :add_column_json,
          command: command_str("add_column", [table, column, :jsonb, options])
      end

      if type.to_s == "virtual" && options[:stored]
        raise_error :add_column_generated_stored, rewrite_blocks: adapter.rewrite_blocks
      end

      if adapter.auto_incrementing_types.include?(type.to_s)
        append = (mysql? || mariadb?) ? "\n\nIf using statement-based replication, this can also generate different values on replicas." : ""
        raise_error :add_column_auto_incrementing,
          rewrite_blocks: adapter.rewrite_blocks,
          append: append
      end

      check_algorithm_option("add_column", *args, **options)

      # not necessarily dangerous, but not necessary
      check_lock_option("add_column", *args, **options)
    end

    def check_add_exclusion_constraint(*args)
      table = args[0]

      unless new_table?(table)
        raise_error :add_exclusion_constraint
      end
    end

    # unlike add_index, we don't make an exception here for new tables
    #
    # with add_index, it's fine to lock a new table even after inserting data
    # since the table won't be in use by the application
    #
    # with add_foreign_key, this would cause issues since it locks the referenced table
    #
    # it's okay to allow if the table is empty, but not a fan of data-dependent checks,
    # since the data in production could be different from development
    #
    # note: adding foreign_keys with create_table is fine
    # since the table is always guaranteed to be empty
    def check_add_foreign_key(*args)
      options = args.extract_options!
      from_table, to_table = args

      validate = options.fetch(:validate, true)
      if postgresql? && validate
        if StrongMigrations.safe_by_default
          safe_add_foreign_key(*args, **options)
          throw :safe
        end

        raise_error :add_foreign_key,
          add_foreign_key_code: command_str("add_foreign_key", [from_table, to_table, options.merge(validate: false)]),
          validate_foreign_key_code: command_str("validate_foreign_key", [from_table, to_table])
      elsif mysql? || mariadb?
        raise_error :add_foreign_key_mysql,
          add_foreign_key_code: command_str("add_foreign_key", [from_table, to_table, options]),
          # TODO exclude some options?
          remove_foreign_key_code: command_str("remove_foreign_key", [from_table, to_table, options])
      end
    end

    def check_add_index(*args)
      options = args.extract_options!
      table, columns = args

      if columns.is_a?(Array) && columns.size > 3 && !options[:unique]
        raise_error :add_index_columns, header: "Best practice"
      end

      # safe_by_default goes through this path as well
      if postgresql? && options[:algorithm] == :concurrently && adapter.index_corruption?
        raise_error :add_index_corruption
      end

      # safe to add non-concurrently to new tables (even after inserting data)
      # since the table won't be in use by the application
      if postgresql? && options[:algorithm] != :concurrently && !new_table?(table)
        if StrongMigrations.safe_by_default
          safe_add_index(*args, **options)
          throw :safe
        end

        raise_error :add_index, command: command_str("add_index", [table, columns, options.merge(algorithm: :concurrently)])
      end

      check_algorithm_option("add_index", *args, **options)

      check_lock_option("add_index", *args, **options)
    end

    def check_add_reference(method, *args)
      options = args.extract_options!
      table, reference = args

      if postgresql?
        index_value = options.fetch(:index, true)
        concurrently_set = index_value.is_a?(Hash) && index_value[:algorithm] == :concurrently
        index_unsafe = index_value && !concurrently_set

        foreign_key_value = options[:foreign_key]
        validate_false = foreign_key_value.is_a?(Hash) && foreign_key_value[:validate] == false
        foreign_key_unsafe = foreign_key_value && !validate_false

        if index_unsafe || foreign_key_unsafe
          if index_value.is_a?(Hash)
            options = options.merge(index: index_value.merge(algorithm: :concurrently))
          elsif index_value
            options = options.merge(index: {algorithm: :concurrently})
          end

          if StrongMigrations.safe_by_default
            safe_add_reference(*args, **options)
            throw :safe
          end

          if foreign_key_unsafe
            options.delete(:foreign_key)
            headline = "Adding a foreign key blocks writes on both tables."
            append = "\n\nThen add the foreign key in separate migrations."
          else
            headline = "Adding an index non-concurrently locks the table."
          end

          raise_error :add_reference,
            headline: headline,
            command: command_str(method, [table, reference, options]),
            append: append
        end
      elsif mysql? || mariadb?
        if options[:foreign_key]
          raise_error :add_reference,
            headline: "Adding a foreign key blocks writes on both tables.",
            command: command_str(method, [table, reference, options.except(:foreign_key)]),
            append: "\n\nThen add the foreign key in a separate migration."
        end
      end

      check_algorithm_option("add_reference", *args, **options)

      # not necessarily dangerous, but not necessary
      check_lock_option("add_reference", *args, **options)

      if (mysql? || mariadb?) && !new_table?(table)
        index_value = options[:index]
        copy_set = index_value.is_a?(Hash) && index_value[:algorithm] == :copy
        if copy_set
          index_value = index_value.except(:algorithm)
          if index_value.empty?
            options = options.except(:index)
          else
            options = options.merge(index: index_value)
          end
          raise_error :copy_algorithm, command: command_str("add_reference", args + [options])
        end

        if ar_version >= 8.2
          lock = index_value.is_a?(Hash) && index_value[:lock]
          if [:shared, :exclusive].include?(lock)
            index_value = index_value.except(:lock)
            if index_value.empty?
              options = options.except(:index)
            else
              options = options.merge(index: index_value)
            end
            raise_error :lock_option,
              command: command_str(method, args + [options]),
              lock_type: lock.to_s,
              lock_blocks: lock == :shared ? "reads" : "reads and writes"
          end
        end
      end
    end

    def check_add_unique_constraint(*args)
      args.extract_options!
      table, column = args

      # column and using_index cannot be used together
      # check for column to ensure error message can be generated
      if column && !new_table?(table)
        index_name = connection.index_name(table, {column: column})
        raise_error :add_unique_constraint,
          index_command: command_str("add_index", [table, column, {unique: true, algorithm: :concurrently}]),
          constraint_command: command_str("add_unique_constraint", [table, {using_index: index_name}]),
          remove_command: command_str("remove_unique_constraint", [table, column])
      end
    end

    def check_change_column(*args)
      options = args.extract_options!
      table, column, type = args

      safe = false
      table_columns = connection.columns(table) rescue []
      existing_column = table_columns.find { |c| c.name.to_s == column.to_s }
      if existing_column
        existing_type = existing_column.sql_type.sub(/\(\d+(,\d+)?\)/, "")
        safe = adapter.change_type_safe?(table, column, type, options, existing_column, existing_type)
      end

      # unsafe to set NOT NULL for safe types with Postgres
      # TODO check if safe for MySQL and MariaDB
      if safe && existing_column.null && options[:null] == false
        raise_error :change_column_with_not_null
      end

      raise_error :change_column, rewrite_blocks: adapter.rewrite_blocks unless safe

      # constraints must be rechecked
      # Postgres recommends dropping constraints before and adding them back
      # https://www.postgresql.org/docs/current/ddl-alter.html#DDL-ALTER-COLUMN-TYPE
      if postgresql?
        constraints = adapter.constraints(table, column)
        if constraints.any?
          change_commands = []
          constraints.each do |c|
            change_commands << command_str("remove_check_constraint", [table, c.expression, {name: c.name}])
          end
          change_commands << command_str("change_column", args + [options])
          constraints.each do |c|
            change_commands << command_str("add_check_constraint", [table, c.expression, {name: c.name, validate: false}])
          end

          validate_commands = []
          constraints.each do |c|
            validate_commands << command_str("validate_check_constraint", [table, {name: c.name}])
          end

          raise_error :change_column_constraint,
            change_column_code: change_commands.join("\n    "),
            validate_constraint_code: validate_commands.join("\n    ")
        end
      end

      check_algorithm_option("change_column", *args, **options)

      # not necessarily dangerous, but not necessary
      check_lock_option("change_column", *args, **options)
    end

    def check_change_column_default(*args)
      table, column, _default_or_changes = args

      # just check ActiveRecord::Base, even though can override on model
      partial_inserts = ActiveRecord::Base.partial_inserts

      if partial_inserts && !new_column?(table, column)
        raise_error :change_column_default,
          config: "partial_inserts"
      end
    end

    def check_change_column_null(*args)
      table, column, null, default = args
      if !null
        if postgresql?
          if StrongMigrations.safe_by_default
            check_safe_change_column_null(table, column, default)
          else
            constraints = connection.check_constraints(table)
            safe = constraints.any? { |c| c.options[:validate] && (c.expression == "#{column} IS NOT NULL" || c.expression == "#{connection.quote_column_name(column)} IS NOT NULL") }

            unless safe
              expression = "#{quote_column_if_needed(column)} IS NOT NULL"

              # match https://github.com/nullobject/rein
              constraint_name = "#{table}_#{column}_null"
              if adapter.max_constraint_name_length && constraint_name.bytesize > adapter.max_constraint_name_length
                constraint_name = connection.check_constraint_options(table, expression, {})[:name]
              end

              add_args = [table, expression, {name: constraint_name, validate: false}]
              validate_args = [table, {name: constraint_name}]
              change_args = [table, column, null]
              remove_args = [table, {name: constraint_name}]

              add_constraint_code = command_str("add_check_constraint", add_args)

              up_code = String.new(command_str("validate_check_constraint", validate_args))
              up_code << "\n    #{command_str("change_column_null", change_args)}"
              up_code << "\n    #{command_str("remove_check_constraint", remove_args)}"
              down_code = "#{add_constraint_code}\n    #{command_str("change_column_null", [table, column, true])}"
              validate_constraint_code = "def up\n    #{up_code}\n  end\n\n  def down\n    #{down_code}\n  end"

              raise_error :change_column_null_postgresql,
                add_constraint_code: add_constraint_code,
                validate_constraint_code: validate_constraint_code
            end
          end
        elsif mysql? || mariadb?
          unless adapter.strict_mode?
            raise_error :change_column_null_mysql
          end
        end

        if !default.nil?
          raise_error :change_column_null,
            code: backfill_code(table, column, default)
        end
      end
    end

    def check_safe_change_column_null(table, column, default)
      constraints = table_check_constraints(table)
      helper = program_check_constraint(constraints, table, column)
      evidence = constraints.find { |c| constraint_validated?(c) && null_check_constraint?(c, column) }

      if helper
        # A previous attempt added our auxiliary constraint. Confirm it still
        # represents this column before validating and removing it.
        constraint_name = constraint_name_for(helper)
      elsif evidence
        # A validated check that actually covers this column is enough
        # evidence. Leave it untouched and let the original call run.
        return
      else
        # Create an auxiliary constraint whose deterministic name identifies
        # it as ours. Its definition is checked before it is validated.
        constraint_name = next_check_constraint_name(constraints, table, column)
      end

      add_args, validate_args, change_args, remove_args = change_column_null_args(table, column, constraint_name)
      safe_change_column_null(add_args, validate_args, change_args, remove_args, table, column, default, constraints)
      throw :safe
    end

    def change_column_null_args(table, column, constraint_name)
      expression = null_check_expression(column)
      add_args = [table, expression, {name: constraint_name, validate: false}]
      validate_args = [table, {name: constraint_name}]
      change_args = [table, column, false]
      remove_args = [table, {name: constraint_name}]

      [add_args, validate_args, change_args, remove_args]
    end

    def check_change_table
      raise_error :change_table, header: "Possibly dangerous operation"
    end

    def check_create_join_table(*args)
      options = args.extract_options!

      raise_error :create_table if options[:force]

      # TODO keep track of new table of add_index check
    end

    def check_create_table(*args)
      options = args.extract_options!
      table, _ = args

      raise_error :create_table if options[:force]

      # keep track of new table of add_index check
      @new_tables << table.to_s
    end

    def check_execute
      raise_error :execute, header: "Possibly dangerous operation"
    end

    # supports algorithm and lock options, but always raises
    def check_remove_column(method, *args)
      columns =
        case method
        when :remove_timestamps
          [:created_at, :updated_at]
        when :remove_column
          [args[1]]
        when :remove_columns
          if args.last.is_a?(Hash)
            args[1..-2]
          else
            args[1..-1]
          end
        else
          options = args[2] || {}
          reference = args[1]
          cols = []
          cols << "#{reference}_type".to_sym if options[:polymorphic]
          cols << "#{reference}_id".to_sym
          cols
        end

      code = "self.ignored_columns += #{columns.map(&:to_s).inspect}"

      raise_error :remove_column,
        model: model_name(args[0]),
        code: code,
        command: command_str(method, args),
        column_suffix: columns.size > 1 ? "s" : ""
    end

    def check_remove_index(*args)
      options = args.extract_options!
      table, _ = args

      if postgresql? && options[:algorithm] != :concurrently && !new_table?(table)
        # avoid suggesting extra (invalid) args
        args = args[0..1] unless StrongMigrations.safe_by_default

        if StrongMigrations.safe_by_default
          safe_remove_index(*args, **options)
          throw :safe
        end

        raise_error :remove_index, command: command_str("remove_index", args + [options.merge(algorithm: :concurrently)])
      end

      check_algorithm_option("remove_index", *args, **options)

      # not necessarily dangerous, but not necessary
      check_lock_option("remove_index", *args, **options)
    end

    # supports algorithm and lock options, but always raises
    def check_rename_column
      raise_error :rename_column
    end

    def check_rename_enum_value(*args)
      options = args.extract_options!
      type_name, _ = args

      raise_error :rename_enum_value,
        command: command_str("add_enum_value", [type_name, options[:to], {after: options[:from]}])
    end

    def check_rename_schema
      raise_error :rename_schema
    end

    def check_rename_table
      raise_error :rename_table
    end

    def check_validate_check_constraint
      if postgresql? && adapter.writes_blocked?
        raise_error :validate_check_constraint
      end
    end

    def check_validate_foreign_key
      if postgresql? && adapter.writes_blocked?
        raise_error :validate_foreign_key
      end
    end

    # helpers

    # Only constraints on the actual table can count as evidence.
    #
    # With a real Postgres connection, resolve the relation the same way DDL
    # does (including the search path for unqualified names) so a same-named
    # table in another schema is never included. A test double only needs to
    # provide check_constraints; constraints that report a schema are still
    # filtered against the table being changed.
    def table_check_constraints(table)
      return postgresql_check_constraints(table) if real_postgresql_connection?

      connection.check_constraints(table).select { |constraint| constraint_applies_to_table?(constraint, table) }
    end

    def real_postgresql_connection?
      defined?(ActiveRecord::ConnectionAdapters::PostgreSQLAdapter) &&
        connection.is_a?(ActiveRecord::ConnectionAdapters::PostgreSQLAdapter)
    end

    def postgresql_check_constraints(table)
      quoted_table = connection.quote(connection.quote_table_name(table))
      rows = connection.select_all(<<~SQL)
        SELECT
          c.conname,
          pg_get_constraintdef(c.oid, true) AS constraintdef,
          c.convalidated AS valid
        FROM pg_constraint c
        WHERE c.contype = 'c' AND
          c.conrelid = to_regclass(#{quoted_table})::oid
      SQL

      definition_class =
        if ActiveRecord::ConnectionAdapters.const_defined?(:CheckConstraintDefinition, false)
          ActiveRecord::ConnectionAdapters::CheckConstraintDefinition
        else
          Struct.new(:table_name, :expression, :options) do
            def name
              options[:name]
            end

            def validate?
              options[:validate]
            end
          end
        end

      rows.map do |row|
        definition = row["constraintdef"].to_s
        expression = definition[/CHECK \((.+)\)/m, 1] || definition

        definition_class.new(table, expression, {name: row["conname"], validate: truthy_validate(row["valid"])})
      end
    end

    def truthy_validate(value)
      value == true || value.to_s == "t"
    end

    def constraint_applies_to_table?(constraint, table)
      return true unless constraint.respond_to?(:table_name)

      constraint_table = constraint.table_name
      return true if constraint_table.nil? || constraint_table.to_s.empty?

      requested_schema, requested_name = split_table_name(table)
      constraint_schema, constraint_name = split_table_name(constraint_table)

      return false unless constraint_name == requested_name
      return true unless constraint_schema

      if requested_schema
        constraint_schema == requested_schema
      else
        # an unqualified table resolves relative to the current schema
        constraint_schema == current_schema_name
      end
    end

    def split_table_name(table)
      parts = table.to_s.scan(/[^".]+|"[^"]*"/)
      if parts.size > 1
        [unquote_identifier(parts[-2]), unquote_identifier(parts[-1])]
      else
        [nil, unquote_identifier(parts.last.to_s)]
      end
    end

    def unquote_identifier(identifier)
      identifier.to_s.delete_prefix('"').delete_suffix('"')
    end

    def current_schema_name
      if connection.respond_to?(:current_schema)
        schema = connection.current_schema
        return schema.to_s unless schema.nil?
      end

      "public"
    end

    def constraint_name_for(constraint)
      name = constraint.name if constraint.respond_to?(:name)
      name = constraint.options[:name] if name.nil? && constraint.respond_to?(:options)
      name.to_s
    end

    def constraint_validated?(constraint)
      value =
        if constraint.respond_to?(:validate?)
          constraint.validate?
        elsif constraint.respond_to?(:options)
          constraint.options.fetch(:validate, true)
        else
          true
        end

      value == true || value.to_s == "t"
    end

    # The check must be exactly "<column> IS NOT NULL". A constraint with the
    # same name but a different column or a different definition is not
    # evidence for this column.
    def null_check_constraint?(constraint, constraint_column)
      expression = constraint.expression.to_s.strip

      # Postgres can wrap the expression in extra parentheses
      expression = expression[1..-2].strip while expression.start_with?("(") && expression.end_with?(")")

      candidates = [constraint_column.to_s, connection.quote_column_name(constraint_column)].uniq
      candidates.any? { |candidate| /\A#{Regexp.escape(candidate)}\s+IS\s+NOT\s+NULL\z/.match?(expression) }
    end

    # Identifies an auxiliary constraint left behind by an earlier attempt of
    # this same change. Both the deterministic name and the definition must
    # match, so a constraint that merely happens to share a name is ignored.
    def program_check_constraint(constraints, table, constraint_column)
      names = helper_check_constraint_names(table, constraint_column)
      constraints.find { |constraint| names.include?(constraint_name_for(constraint)) && null_check_constraint?(constraint, constraint_column) }
    end

    def next_check_constraint_name(constraints, table, constraint_column)
      helper_check_constraint_names(table, constraint_column).each do |name|
        return name unless constraints.any? { |constraint| constraint_name_for(constraint) == name }
      end

      raise StrongMigrations::Error, "Could not find an available check constraint name"
    end

    def null_check_expression(constraint_column)
      "#{quote_column_if_needed(constraint_column)} IS NOT NULL"
    end

    def helper_check_constraint_names(table, constraint_column)
      CHECK_HELPER_MAX_VARIANTS.times.map do |variant|
        helper_check_constraint_name(table, constraint_column, variant)
      end.uniq
    end

    # The name is derived from the table and column only, so the same
    # auxiliary constraint is recognized across retries and across equivalent
    # expression formatting. The definition is checked separately, so a
    # same-named constraint for another column or another definition is never
    # adopted or removed.
    def helper_check_constraint_name(table, constraint_column, variant)
      digest = Digest::SHA256.hexdigest([table.to_s, constraint_column.to_s, variant].join("\0"))
      name = "#{CHECK_HELPER_PREFIX}#{digest[0, 10]}#{CHECK_HELPER_SUFFIX}"

      limit = adapter.max_constraint_name_length
      return name unless limit && name.bytesize > limit

      # Keep the marker and the fixed suffix when they fit, and shorten only
      # the digest; otherwise preserve as much of the marker as possible.
      available = limit - CHECK_HELPER_PREFIX.bytesize - CHECK_HELPER_SUFFIX.bytesize
      if available >= 1
        "#{CHECK_HELPER_PREFIX}#{digest[0, available]}#{CHECK_HELPER_SUFFIX}"
      elsif limit >= 5
        "sm_#{digest[0, limit - 3]}"
      else
        digest[0, [limit, 1].max]
      end
    end

    def postgresql?
      adapter.instance_of?(Adapters::PostgreSQLAdapter)
    end

    def mysql?
      adapter.instance_of?(Adapters::MySQLAdapter)
    end

    def mariadb?
      adapter.instance_of?(Adapters::MariaDBAdapter)
    end

    def ar_version
      ActiveRecord::VERSION::STRING.to_f
    end

    def raise_error(message_key, header: nil, append: nil, **vars)
      return unless StrongMigrations.check_enabled?(message_key, version: version)

      message = StrongMigrations.error_messages[message_key] || "Missing message"
      message = message + append if append

      vars[:migration_name] = @migration.class.name
      vars[:migration_suffix] = migration_suffix
      vars[:base_model] = "ApplicationRecord"

      # escape % not followed by {
      message = message.gsub(/%(?!{)/, "%%") % vars if message.include?("%")
      @migration.stop!(message, header: header || "Dangerous operation detected")
    end

    def check_algorithm_option(method, *args, **options)
      if (mysql? || mariadb?) && options[:algorithm] == :copy && !new_table?(args[0]) && (ar_version >= 8.2 || method == "add_index")
        raise_error :copy_algorithm, command: command_str(method, args + [options.except(:algorithm)])
      end
    end

    def check_lock_option(method, *args, **options)
      if (mysql? || mariadb?) && [:shared, :exclusive].include?(options[:lock]) && !new_table?(args[0]) && ar_version >= 8.2
        raise_error :lock_option,
          command: command_str(method, args + [options.except(:lock)]),
          lock_type: options[:lock].to_s,
          lock_blocks: options[:lock] == :shared ? "reads" : "reads and writes"
      end
    end

    def constraint_str(statement, identifiers)
      # not all identifiers are tables, but this method of quoting should be fine
      statement % identifiers.map { |v| connection.quote_table_name(v) }
    end

    def safety_assured_str(code)
      "safety_assured do\n      execute '#{code}' \n    end"
    end

    def command_str(command, args)
      str_args = args[0..-2].map { |a| a.inspect }

      # prettier last arg
      last_arg = args[-1]
      if last_arg.is_a?(Hash)
        if last_arg.any?
          str_args << last_arg.map do |k, v|
            if v.is_a?(Hash)
              # pretty index: {algorithm: :concurrently}
              "#{k}: {#{v.map { |k2, v2| "#{k2}: #{v2.inspect}" }.join(", ")}}"
            else
              "#{k}: #{v.inspect}"
            end
          end.join(", ")
        end
      else
        str_args << last_arg.inspect
      end

      "#{command} #{str_args.join(", ")}"
    end

    def backfill_code(table, column, default, function = false)
      model = model_name(table)
      if function
        # update_all(column: Arel.sql(default)) also works in newer versions of Active Record
        update_expr = "#{quote_column_if_needed(column)} = #{default}"
        "#{model}.unscoped.in_batches(of: 10000) do |relation| \n      relation.where(#{column}: nil).update_all(#{update_expr.inspect})\n      sleep(0.01)\n    end"
      else
        "#{model}.unscoped.in_batches(of: 10000) do |relation| \n      relation.where(#{column}: nil).update_all #{column}: #{default.inspect}\n      sleep(0.01)\n    end"
      end
    end

    # only quote when needed
    # important! only use for display purposes
    def quote_column_if_needed(column)
      /\A[a-z0-9_]+\z/.match?(column.to_s) ? column : connection.quote_column_name(column)
    end

    def new_table?(table)
      @new_tables.include?(table.to_s)
    end

    def new_column?(table, column)
      new_table?(table) || @new_columns.include?([table.to_s, column.to_s])
    end

    def migration_suffix
      "[#{ActiveRecord::VERSION::MAJOR}.#{ActiveRecord::VERSION::MINOR}]"
    end

    def model_name(table)
      table.to_s.classify
    end
  end
end
