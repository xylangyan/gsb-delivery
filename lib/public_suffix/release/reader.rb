# frozen_string_literal: true

module PublicSuffix
  module Release

    # Label-suffix index that mirrors {PublicSuffix::List#select} while keeping
    # the originating {RuleSpec} identity (costs and provenance).
    #
    # The walk visits the host suffixes from the right-most label upward and
    # looks each suffix up in the rule key index, exactly like the gem reader.
    class RuleIndex

      attr_reader :max_key_depth

      def initialize(specs)
        @by_key = {}
        @max_key_depth = 0
        specs.each do |spec|
          # Last write wins, matching PublicSuffix::List#add on duplicate keys.
          @by_key[spec.key] = spec
          depth = spec.key.split(PublicSuffix::DOT).size
          @max_key_depth = [@max_key_depth, depth].max
        end
      end

      # Returns the matching specs in the gem's select order
      # (shortest suffix key first, longest last).
      def matches(name)
        reversed = name.split(PublicSuffix::DOT).reverse
        limit = [reversed.size, @max_key_depth].min
        query = reversed[0]
        matches = []

        index = 0
        while index < limit
          spec = @by_key[query]
          matches << spec if spec
          index += 1
          query = "#{reversed[index]}#{PublicSuffix::DOT}#{query}" if index < limit
        end

        matches
      end

    end

    # PSL priority ordering used by the joint planner.
    #
    # Mirrors {PublicSuffix::List#find}: an exception encountered in suffix-walk
    # order short-circuits the fold (the earliest such exception wins); for the
    # remaining rules the fold keeps the greatest `length`, and on an equal
    # length the later (deeper) walk element replaces the memo.
    module Precedence

      module_function

      def order(matches)
        exceptions = []
        others = []
        matches.each_with_index do |spec, walk_index|
          if spec.kind == :exception
            exceptions << [spec, walk_index]
          else
            others << [spec, walk_index]
          end
        end

        exception_order = exceptions.sort_by { |_spec, walk_index| walk_index }.map(&:first)
        other_order = others
                      .sort_by { |spec, walk_index| [-spec.rule.length, -walk_index] }
                      .map(&:first)
        exception_order + other_order
      end

      def winner(matches)
        order(matches).first
      end

    end

    # Computes the receipt fields for a host under a single prevailing rule.
    #
    # The success path uses the very same {PublicSuffix::Rule#decompose} math as
    # {PublicSuffix.parse}; the failure path (the gem raises
    # DomainNotAllowed when decomposition has no right part) still reports the
    # suffix the rule reads so rejection rows are preserved.
    module ReceiptCalculator

      module_function

      def compute(name, rule)
        left, right = rule.decompose(name)

        if right.nil? || left.nil?
          return {
            suffix: failure_suffix(name, rule),
            domain: nil,
            registrable: false,
            status: :not_registrable
          }
        end

        prefix_labels = left.split(PublicSuffix::DOT)
        sld = prefix_labels.pop
        domain = sld.nil? ? nil : "#{sld}#{PublicSuffix::DOT}#{right}"

        {
          suffix: right,
          domain: domain,
          registrable: !domain.nil?,
          status: domain.nil? ? :not_registrable : :registrable
        }
      end

      def for_spec(name, spec)
        compute(name, spec.rule)
      end

      def default_result(name)
        compute(name, PublicSuffix::Rule.default)
      end

      def failure_suffix(name, rule)
        case rule
        when PublicSuffix::Rule::Normal
          rule.value
        when PublicSuffix::Rule::Exception
          labels = rule.value.split(PublicSuffix::DOT)
          trimmed = labels[1..]
          trimmed.nil? || trimmed.empty? ? rule.value : trimmed.join(PublicSuffix::DOT)
        when PublicSuffix::Rule::Wildcard
          return name.split(PublicSuffix::DOT).last if rule.value.to_s.empty?

          host_labels = name.split(PublicSuffix::DOT)
          expression_length = rule.length
          if host_labels.size >= expression_length
            host_labels.last(expression_length).join(PublicSuffix::DOT)
          else
            rule.value
          end
        else
          name
        end
      end

    end

    # A real rule-reading mouth: reopens one finished rulebook file/content
    # through the actual {PublicSuffix::List} parser for one caliber.
    #
    # * `:public` parses only the ICANN section (`private_domains: false`).
    # * `:private` parses ICANN plus the PRIVATE DOMAINS section
    #   (`private_domains: true`).
    class Classifier

      attr_reader :list, :caliber, :source_path

      def initialize(list, caliber, source_path: nil)
        @list = list
        @caliber = Release.normalize_caliber(caliber)
        @caliber = PUBLIC if @caliber == BOTH
        @source_path = source_path
      end

      def self.from_file(path, caliber:)
        content = File.read(path, encoding: Encoding::UTF_8)
        from_content(content, caliber: caliber, source_path: path)
      end

      def self.from_content(content, caliber:, source_path: nil)
        caliber = Release.normalize_caliber(caliber)
        caliber = PUBLIC if caliber == BOTH
        list = PublicSuffix::List.parse(content, private_domains: caliber == PRIVATE)
        new(list, caliber, source_path: source_path)
      end

      # Opens the same finished file with both actual reading mouths.
      def self.both_from_file(path)
        {
          PUBLIC  => from_file(path, caliber: PUBLIC),
          PRIVATE => from_file(path, caliber: PRIVATE)
        }
      end

      def classify(name)
        raw = name.to_s
        what = PublicSuffix.normalize(raw)

        if what.is_a?(PublicSuffix::DomainInvalid)
          return Receipt.new(
            raw_host: raw,
            host: best_effort_host(raw),
            caliber: @caliber,
            suffix: nil,
            domain: nil,
            registrable: false,
            status: :invalid,
            reason: what.message
          )
        end

        rule = @list.find(what)
        result = ReceiptCalculator.compute(what, rule)

        Receipt.new(
          raw_host: raw,
          host: what,
          caliber: @caliber,
          suffix: result[:suffix],
          domain: result[:domain],
          registrable: result[:registrable],
          status: result[:status],
          rule_text: rule.rule,
          rule_kind: rule.class.name.split("::").last.downcase,
          reason: result[:registrable] ? nil : "not registrable according to the selected rulebook"
        )
      end

      def classify_all(names)
        names.map { |name| classify(name) }
      end

      private

      def best_effort_host(raw)
        raw.to_s.strip.sub(/\A\./, "").chomp(PublicSuffix::DOT).downcase
      end

    end

    Reader = Classifier

  end
end
