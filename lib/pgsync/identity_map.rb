require "digest"

module PgSync
  # Builds deterministic test values for real identities established by an
  # authoritative identity table. Rows are linked through a shared identity
  # key, never by matching contact values like email addresses, so a shared
  # address between two different people cannot merge them.
  class IdentityMap
    include Utils

    IDENTITY_RULES = ["identity_email", "identity_phone", "identity_name"].freeze

    def self.rule?(value)
      value.is_a?(String) && IDENTITY_RULES.include?(value)
    end

    def initialize(data_source, config)
      @data_source = data_source
      @config = config
      @loaded = false
    end

    def enabled?
      (@config["data_rules"] || {}).values.any? { |rule| self.class.rule?(rule) }
    end

    # loads the authoritative identities once, so every table in the sync run
    # resolves the same real person to the same test value
    def load!
      return if @loaded
      @loaded = true
      return unless enabled?

      settings = @config["identity"] || raise(Error, "identity rules require an `identity` section in the config")
      @table = resolve_table(settings["table"])
      @key = settings["key"]
      @scopes = settings["scopes"] || []
      raise Error, "identity.key is required" unless @key
      raise Error, "identity.scopes must list at least one table" if @scopes.empty?

      rows = @data_source.execute("SELECT * FROM #{quote_ident_full(@table)}")
      @identities = rows.map { |row| row[@key] }.compact.uniq
      raise Error, "Identity table #{@table} contains no rows" if @identities.empty?
    end

    # SQL expression that replaces a contact column based on the row's
    # identity. Rows without a credential in the identity table become NULL
    # rather than being guessed from the original contact value.
    def expression(rule, table, column)
      load!
      unless in_scope?(table)
        raise Error, "Table #{table.full_name} uses identity rule `#{rule}` but is not listed in identity.scopes"
      end

      branches = @identities.map { |key| "WHEN #{literal(key)} THEN #{value_for(rule, key)}" }
      "CASE #{quote_ident_full(table)}.#{quote_ident(@key)} #{branches.join(" ")} ELSE NULL END"
    end

    private

    def value_for(rule, key)
      case rule
      when "identity_email"
        escape("#{token(key, "email")}@example.org")
      when "identity_phone"
        escape(phone(key))
      when "identity_name"
        escape("Test #{token(key, "name")}")
      end
    end

    # derived only from the stable identity key, so no original personal data
    # leaks into the test value and re-runs stay consistent
    def token(key, field)
      Digest::SHA256.hexdigest("pgsync.identity.#{field}.#{key}")[0..7]
    end

    def phone(key)
      (1_000_000_000 + Digest::SHA256.hexdigest("pgsync.identity.phone.#{key}").to_i(16) % 1_000_000_000).to_s
    end

    def literal(value)
      value.is_a?(Integer) ? value.to_s : escape(value)
    end

    def in_scope?(table)
      table.eql?(@table) || @scopes.any? { |pattern| match_pattern?(table, pattern) }
    end

    def match_pattern?(table, pattern)
      regex = Regexp.new('\A' + Regexp.escape(pattern).gsub('\*', '[^\.]*') + '\z')
      regex.match?(table.name) || regex.match?(table.full_name)
    end

    def to_table(value)
      parts = value.split(".")
      case parts.size
      when 1
        Table.new(nil, parts[0])
      when 2
        Table.new(*parts)
      else
        raise Error, "Cannot resolve identity table: #{value}"
      end
    end

    def resolve_table(value)
      table = to_table(value)
      return table if table.schema

      @data_source.tables.find { |t| t.name == table.name } ||
        raise(Error, "Identity table not found in source: #{value}")
    end
  end
end
