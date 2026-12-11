# frozen_string_literal: true

require "json"

module PublicSuffix
  module Release

    PUBLIC  = :public
    PRIVATE = :private
    BOTH    = :both

    CALIBER_ALIASES = {
      "public"          => PUBLIC,
      "icann"           => PUBLIC,
      "icann_domains"   => PUBLIC,
      "public_only"     => PUBLIC,
      "public-only"     => PUBLIC,
      "publiconly"      => PUBLIC,
      "gateway_a"       => PUBLIC,
      "gateway-a"       => PUBLIC,
      "a"               => PUBLIC,
      "0"               => PUBLIC,
      "private"         => PRIVATE,
      "private_domains" => PRIVATE,
      "internal"        => PRIVATE,
      "hosting"         => PRIVATE,
      "private_only"    => PRIVATE,
      "gateway_b"       => PRIVATE,
      "gateway-b"       => PRIVATE,
      "b"               => PRIVATE,
      "1"               => PRIVATE,
      "both"            => BOTH,
      "all"             => BOTH,
      "all_calibers"    => BOTH,
      "*"               => BOTH
    }.freeze

    def self.normalize_caliber(value)
      return PUBLIC if value.nil?
      return value if value == PUBLIC || value == PRIVATE || value == BOTH

      key = value.to_s.strip.downcase
      CALIBER_ALIASES.fetch(key) do
        raise ArgumentError, "unknown rule caliber/reading mouth: #{value.inspect}"
      end
    end

    # Expands a caliber into the concrete reader calibers it requests.
    def self.calibers_for(value)
      caliber = normalize_caliber(value)
      caliber == BOTH ? [PUBLIC, PRIVATE] : [caliber]
    end

    def self.normalize_cost(value)
      return 0 if value.nil?

      if value.is_a?(Numeric)
        raise ArgumentError, "rule cost must be non-negative, got #{value.inspect}" if value.negative?

        return value
      end

      text = value.to_s.strip
      cost =
        if text.match?(/\A[+-]?\d+\z/)
          Integer(text, 10)
        else
          Float(text)
        end

      raise ArgumentError, "rule cost must be non-negative, got #{value.inspect}" if cost.negative?

      cost
    rescue ArgumentError => e
      raise ArgumentError, "invalid rule cost #{value.inspect}: #{e.message}"
    end

    def self.normalize_domain_field(value)
      return nil if value.nil?
      text = value.to_s.strip.downcase
      text = text.chomp(PublicSuffix::DOT) unless text.empty?
      text.empty? ? nil : text
    end

    # Looks up a record field accepting both string and symbol keys and the
    # common vocabulary aliases used by scenario files and direct API calls.
    module RecordSupport

      module_function

      def value(record, *keys)
        keys.each do |key|
          [key.to_s, key.to_sym].each do |candidate|
            if record.key?(candidate) && !record[candidate].nil? && record[candidate] != ""
              return record[candidate]
            end
          end
        end
        nil
      end

    end

    # A single approved source rule with its issuance cost and provenance.
    class RuleSpec

      def self.coerce(record)
        return record if record.is_a?(RuleSpec)
        raise ArgumentError, "RuleSpec expects a Hash or RuleSpec, got #{record.class}" unless record.is_a?(Hash)

        pattern = RecordSupport.value(record, :pattern, :rule, :text, :suffix, :rule_text, :value, :name)
        raise ArgumentError, "rule record missing rule/pattern: #{record.inspect}" if pattern.nil?

        approved =
          if record.key?(:approved) || record.key?("approved")
            ApprovedTruth.coerce(RecordSupport.value(record, :approved))
          elsif record.key?(:is_approved) || record.key?("is_approved")
            ApprovedTruth.coerce(RecordSupport.value(record, :is_approved))
          else
            true
          end

        new(
          id: RecordSupport.value(record, :id, :rule_id, :key, :code),
          pattern: pattern,
          section: RecordSupport.value(record, :section, :caliber, :scope, :type, :domain_type, :kind) || PUBLIC,
          cost: RecordSupport.value(record, :cost, :fee, :price, :weight, :charge, :output_cost) || 0,
          approved: approved,
          source: RecordSupport.value(record, :source, :origin, :provenance, :region, :provider, :document)
        )
      end

      attr_reader :id, :pattern, :section, :cost, :source, :approved, :rule

      def initialize(id: nil, pattern:, section: PUBLIC, cost: 0, approved: true, source: nil)
        @pattern = pattern.to_s.strip
        raise ArgumentError, "rule pattern must not be empty" if @pattern.empty?

        @section  = Release.normalize_caliber(section)
        @section  = PUBLIC if @section == BOTH
        @cost     = Release.normalize_cost(cost)
        @approved = approved.nil? ? true : ApprovedTruth.coerce(approved)
        @source   = source.nil? ? nil : source.to_s
        @id       = id.nil? || id.to_s.empty? ? derive_id : id.to_s
        @rule     = PublicSuffix::Rule.factory(@pattern, private: @section == PRIVATE)
      end

      def public?  = @section == PUBLIC
      def private? = @section == PRIVATE
      def approved? = @approved

      def kind
        @rule.class.name.split("::").last.downcase.to_sym
      end

      # Index key used by {PublicSuffix::List}: the rule value without the marker.
      def key
        @rule.value
      end

      # Canonical PSL line text (with `*` / `!` markers).
      def rule_text
        @rule.rule
      end

      def visible_in?(caliber)
        caliber == PRIVATE || public?
      end

      def to_h
        {
          "id" => @id,
          "rule" => rule_text,
          "pattern" => @pattern,
          "section" => @section.to_s,
          "caliber" => @section.to_s,
          "kind" => kind.to_s,
          "cost" => @cost,
          "approved" => @approved,
          "source" => @source
        }
      end

      private

      def derive_id
        "rule-#{[@section.to_s, @pattern].hash.to_s(36)}"
      end

    end

    # Truth coercion for approval flags coming from JSON/CSV.
    module ApprovedTruth
      TRUE_VALUES = %w[true yes y 1 t approved keep retained].freeze
      FALSE_VALUES = %w[false no n 0 f rejected dropped removed unapproved].freeze

      module_function

      def coerce(value)
        return value if value == true || value == false
        return true if value.is_a?(Numeric) && value.to_i == 1
        text = value.to_s.strip.downcase
        return true if TRUE_VALUES.include?(text)
        return false if FALSE_VALUES.include?(text)
        raise ArgumentError, "cannot interpret approved flag: #{value.inspect}"
      end
    end

    # One signed-off host expectation for one reading caliber.
    class SignOffRow

      def self.coerce(record)
        return record if record.is_a?(SignOffRow)
        raise ArgumentError, "SignOffRow expects a Hash or SignOffRow, got #{record.class}" unless record.is_a?(Hash)

        host = RecordSupport.value(record, :host, :name, :hostname, :domain, :fqdn, :input)
        raise ArgumentError, "sign-off record missing host: #{record.inspect}" if host.nil?

        new(
          host: host,
          caliber: RecordSupport.value(record, :caliber, :scope, :mouth, :gateway, :profile, :reading) || PUBLIC,
          suffix: RecordSupport.value(record, :suffix, :actual_suffix, :expected_suffix, :tld, :public_suffix),
          domain: RecordSupport.value(record, :domain, :registrable_domain, :expected_domain, :registrable_domain_value),
          registrable: RecordSupport.value(record, :registrable, :is_registrable, :allowed, :valid),
          rule_id: RecordSupport.value(record, :rule_id, :expected_rule, :witness_rule),
          source: RecordSupport.value(record, :source, :origin, :region),
          note: RecordSupport.value(record, :note, :comment, :remark),
          index: RecordSupport.value(record, :index)
        )
      end

      attr_reader :index, :raw_host, :host, :caliber, :suffix, :domain,
                  :registrable, :rule_id, :source, :note, :normalize_error

      def initialize(host:, caliber: PUBLIC, suffix: nil, domain: nil,
                    registrable: nil, rule_id: nil, source: nil, note: nil, index: nil)
        @index = index
        @raw_host = host.to_s
        @caliber = Release.normalize_caliber(caliber)

        normalized = PublicSuffix.normalize(@raw_host)
        if normalized.is_a?(PublicSuffix::DomainInvalid)
          @host = best_effort_host(@raw_host)
          @normalize_error = normalized.message
        else
          @host = normalized
          @normalize_error = nil
        end

        @suffix = suffix.nil? || suffix.to_s.empty? ? nil : suffix.to_s.strip.downcase
        @domain = Release.normalize_domain_field(domain)
        @rule_id = rule_id.nil? ? nil : rule_id.to_s
        @source = source.nil? ? nil : source.to_s
        @note = note.nil? ? nil : note.to_s

        @registrable =
          if registrable.nil?
            !@domain.nil?
          else
            ApprovedTruth.coerce(registrable)
          end
      end

      def invalid_input?
        !@normalize_error.nil?
      end

      # A `:both` sign-off row becomes one concrete row per reading mouth.
      def expand
        return [self] if @caliber == PUBLIC || @caliber == PRIVATE

        [PUBLIC, PRIVATE].map do |caliber|
          SignOffRow.new(
            host: @raw_host, caliber: caliber, suffix: @suffix, domain: @domain,
            registrable: @registrable, rule_id: @rule_id, source: @source,
            note: @note, index: @index
          )
        end
      end

      def self.expand_all(rows)
        expanded = Array(rows).flat_map { |row| coerce(row).expand }
        expanded.each_with_index { |row, index| row.index = index }
        expanded
      end

      attr_writer :index

      # Returns true when a receipt produced by a real reading mouth matches the sign-off.
      def matches_receipt?(receipt, compare_suffix: true)
        return false unless receipt.caliber == @caliber
        return false unless receipt.registrable == @registrable
        return false unless Release.normalize_domain_field(receipt.domain) == @domain

        if compare_suffix && @suffix
          return false unless receipt.suffix.to_s.downcase == @suffix
        end

        true
      end

      def expected_h
        {
          "host" => @host,
          "caliber" => @caliber.to_s,
          "suffix" => @suffix,
          "domain" => @domain,
          "registrable" => @registrable
        }
      end

      def to_h
        expected_h.merge(
          "raw_host" => @raw_host,
          "rule_id" => @rule_id,
          "source" => @source,
          "note" => @note,
          "normalize_error" => @normalize_error
        ).compact
      end

      private

      def best_effort_host(raw)
        raw.to_s.strip.sub(/\A\./, "").chomp(PublicSuffix::DOT).downcase
      end

    end

    # The receipt returned by a gateway reading mouth for a single host name.
    class Receipt

      attr_reader :raw_host, :host, :caliber, :suffix, :domain, :registrable,
                  :status, :rule_text, :rule_kind, :rule_id, :source, :reason

      def initialize(raw_host:, host:, caliber:, suffix:, domain:, registrable:,
                     status:, rule_text: nil, rule_kind: nil, rule_id: nil,
                     source: nil, reason: nil)
        @raw_host    = raw_host.to_s
        @host        = host.to_s
        @caliber     = Release.normalize_caliber(caliber)
        @suffix      = suffix
        @domain      = domain
        @registrable = !!registrable
        @status      = status.to_s
        @rule_text   = rule_text
        @rule_kind   = rule_kind.to_s if rule_kind
        @rule_id     = rule_id
        @source      = source
        @reason      = reason
      end

      def registrable?
        @registrable
      end

      alias allowed? registrable?

      def to_h
        {
          "name" => @raw_host,
          "raw_host" => @raw_host,
          "host" => @host,
          "caliber" => @caliber.to_s,
          "suffix" => @suffix,
          "actual_suffix" => @suffix,
          "tld" => @suffix,
          "domain" => @domain,
          "registrable_domain" => @domain,
          "registrable" => @registrable,
          "is_registrable" => @registrable,
          "status" => @status,
          "rule" => @rule_text,
          "rule_text" => @rule_text,
          "rule_kind" => @rule_kind,
          "rule_id" => @rule_id,
          "source" => @source,
          "reason" => @reason
        }
      end

      def to_json(*args)
        JSON.generate(to_h, *args)
      end

    end

    # One sign-off row compared against the receipt re-read from the finished book.
    class Comparison

      attr_reader :row, :receipt, :matched, :differences

      def initialize(row, receipt)
        @row = row
        @receipt = receipt
        @differences = diff_fields(row, receipt)
        @matched = @differences.empty?
      end

      def to_h
        {
          "index" => @row.index,
          "host" => @row.host,
          "raw_host" => @row.raw_host,
          "caliber" => @row.caliber.to_s,
          "matched" => @matched,
          "differences" => @differences,
          "expected" => @row.expected_h,
          "actual" => @receipt.to_h
        }
      end

      private

      def diff_fields(row, receipt)
        diffs = []
        diffs << "registrable" if receipt.registrable != row.registrable
        if Release.normalize_domain_field(receipt.domain) != row.domain
          diffs << "domain: expected #{row.domain.inspect}, got #{receipt.domain.inspect}"
        end
        if row.suffix && receipt.suffix.to_s.downcase != row.suffix
          diffs << "suffix: expected #{row.suffix.inspect}, got #{receipt.suffix.inspect}"
        end
        diffs
      end

    end

    # A host that blocks joint release, with the source rules that can be checked.
    class StuckHost

      attr_reader :host, :raw_host, :caliber, :reason, :expected, :actual, :related_rules, :row_index

      def initialize(host:, caliber:, reason:, expected: nil, actual: nil,
                     related_rules: [], raw_host: nil, row_index: nil)
        @host = host
        @raw_host = raw_host || host
        @caliber = Release.normalize_caliber(caliber)
        @reason = reason
        @expected = expected
        @actual = actual
        @related_rules = related_rules
        @row_index = row_index
      end

      def to_h
        {
          "host" => @host,
          "raw_host" => @raw_host,
          "caliber" => @caliber.to_s,
          "reason" => @reason,
          "expected" => @expected,
          "actual" => @actual,
          "row_index" => @row_index,
          "related_rules" => @related_rules.map(&:to_h)
        }
      end

    end

  end
end
