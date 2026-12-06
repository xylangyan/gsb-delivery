# frozen_string_literal: true

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

module PublicSuffix

  # Offline archive auditing with the Public Suffix List.
  #
  # The archive keeps a small, frozen catalogue of rule versions. Each version
  # contains the approved public (ICANN) rules and the approved private rules.
  # Public rules determine the platform of a saved host, private rules refine
  # the tenant inside that platform. Observations of hosts are counted once,
  # under exactly one complete rule version.
  module Archive

    # Raised when an archive document cannot be interpreted.
    class Error < PublicSuffix::Error
    end

    # Raised when the number of feasible rule-version assignments exceeds the
    # configured enumeration limit.
    class TooManySolutions < Error
    end

    # The date a version starts to apply, both ends are inclusive.
    #
    # A version without +from+ has no lower bound, a version without +to+ has
    # no upper bound.
    class Version

      attr_reader :id, :rule_set, :effective_from, :effective_to, :index

      def initialize(id:, public_rules: [], private_rules: [],
                     effective_from: nil, effective_to: nil, public: nil, private: nil)
        @id               = id.to_s
        @rule_set         = RuleSet.new(
          public_rules: public || public_rules || [],
          private_rules: private || private_rules || []
        )
        @effective_from   = Archive.parse_date(effective_from)
        @effective_to     = Archive.parse_date(effective_to)
        @index            = nil

        if @effective_from && @effective_to && @effective_from > @effective_to
          raise Error, "version `#{@id}` ends before it starts"
        end
      end

      def public_rules
        rule_set.public_rules
      end

      def private_rules
        rule_set.private_rules
      end

      # @api internal
      def index=(value)
        @index = value
      end

      def applies_on?(date)
        date = Archive.parse_date(date)
        return false if date.nil?
        return false if effective_from && date < effective_from
        return false if effective_to && date > effective_to

        true
      end

      # Checks whether the effective interval of this version overlaps the
      # given (inclusive) observation window.
      def overlaps?(from, to)
        from = Archive.parse_date(from)
        to   = Archive.parse_date(to)

        return false if to && effective_from && effective_from > to
        return false if from && effective_to && effective_to < from

        true
      end

      def to_h
        {
          "id"             => id,
          "public_rules"   => public_rules,
          "private_rules"  => private_rules,
          "effective_from" => Archive.format_date(effective_from),
          "effective_to"   => Archive.format_date(effective_to),
        }
      end

    end

    # A frozen public/private rule table.
    #
    # Public rules are kept in their own {PublicSuffix::List}; private rules
    # are appended to a second list used for tenant resolution. The private
    # flag is preserved on the rule objects, so the same parser entry points
    # used by the rest of the library keep working.
    class RuleSet

      attr_reader :public_rules, :private_rules

      def initialize(public_rules: [], private_rules: [])
        @public_rules  = normalize(public_rules)
        @private_rules = normalize(private_rules)
        @public_list   = build_list(@public_rules, private: false)
        @full_list     = build_list(@public_rules, private: false)
        @private_rules.each do |rule|
          @full_list << PublicSuffix::Rule.factory(rule, private: true)
        end
        @classifications = {}
      end

      def public_list
        @public_list
      end

      def full_list
        @full_list
      end

      # Classifies a saved host with the actual parser.
      #
      # Returns a {Classification} with:
      #
      # * +platform+ - the registrable domain under public rules only;
      # * +tenant+   - the registrable domain under public and approved
      #                private rules, or nil when the host is not registrable
      #                above the matched private suffix;
      # * +status+   - one of +:tenant+, +:unresolved_tenant+, +:public_only+,
      #                +:unrecognized+;
      # * +public_rule+ and +private_rule+ - the actual prevailing rules.
      def classify(host)
        key = host.to_s
        @classifications[key] ||= classify_uncached(key)
      end

      private

      def classify_uncached(host)
        name = PublicSuffix.normalize(host)
        return Classification.new(host: host, status: :unrecognized) if name.is_a?(PublicSuffix::DomainInvalid)

        public_match = @public_list.find(name, default: nil)
        platform     = parse(name, @public_list)
        if platform.nil? || platform.domain.nil?
          return Classification.new(
            host: host, status: :unrecognized, public_rule: rule_of(public_match)
          )
        end

        full_match = @full_list.find(name, default: nil)
        private_match = full_match if full_match && full_match.private && full_match != public_match

        if private_match.nil?
          return Classification.new(
            host: host,
            platform: platform.domain,
            tenant: platform.domain,
            public_rule: rule_of(public_match),
            private_rule: nil,
            status: :public_only
          )
        end

        resolved = parse(name, @full_list)
        if resolved.nil? || resolved.domain.nil?
          return Classification.new(
            host: host,
            platform: platform.domain,
            public_rule: rule_of(public_match),
            private_rule: rule_of(private_match),
            status: :unresolved_tenant
          )
        end

        Classification.new(
          host: host,
          platform: platform.domain,
          tenant: resolved.domain,
          public_rule: rule_of(public_match),
          private_rule: rule_of(private_match),
          status: :tenant
        )
      end

      def build_list(rules, private:)
        PublicSuffix::List.new.tap do |list|
          rules.each { |rule| list << PublicSuffix::Rule.factory(rule, private: private) }
        end
      end

      def parse(name, list)
        PublicSuffix.parse(name, list: list, default_rule: nil)
      rescue PublicSuffix::DomainInvalid
        nil
      end

      def rule_of(rule)
        rule && rule.rule
      end

      def normalize(rules)
        Array(rules).each_with_object([]) do |rule, entries|
          rule.to_s.each_line do |line|
            line = line.strip
            next if line.empty?
            next if line.start_with?("//")
            next if line.start_with?("=")

            entries << line
          end
        end.uniq
      end

    end

    # The result of parsing one host under one rule version.
    class Classification

      attr_reader :host, :platform, :tenant, :status, :public_rule, :private_rule

      def initialize(host:, platform: nil, tenant: nil, status:, public_rule: nil, private_rule: nil)
        @host         = host
        @platform     = platform
        @tenant       = tenant
        @status       = status
        @public_rule  = public_rule
        @private_rule = private_rule
      end

      def [](name)
        public_send(name)
      end

      def to_h
        {
          "host"         => host,
          "platform"     => platform,
          "tenant"       => tenant,
          "status"       => status.to_s,
          "public_rule"  => public_rule,
          "private_rule" => private_rule,
        }
      end

    end

    class << self

      def parse_date(value)
        case value
        when nil then nil
        when Date then value
        when Time then value.to_date
        when DateTime then value.to_date
        when String then Date.iso8601(value)
        else
          return value.to_date if value.respond_to?(:to_date)

          raise Error, "unsupported date `#{value.inspect}`"
        end
      rescue ArgumentError
        raise Error, "invalid date `#{value.inspect}`"
      end

      def format_date(value)
        value && value.iso8601
      end

    end

  end

end
