# frozen_string_literal: true

module PublicSuffix
  module Release

    # Builds a deterministic month-end style workload from the bundled PSL
    # snapshot: thousands of priced approved rules (plus unapproved source
    # rules that must be filtered out), tens of thousands of signed-off hosts
    # whose expectations are read from the approved book through both calibers,
    # and a raw pre-release batch that keeps every rejection.
    module Demo

      PSL_PATH = File.expand_path("../../../data/list.txt", __dir__)
      TESTS_PATH = File.expand_path("../../../test/tests.txt", __dir__)

      module_function

      def load_source_rules(cost_seed: 1)
        section = PUBLIC
        rules = []
        index = 0

        File.readlines(PSL_PATH, encoding: Encoding::UTF_8).each do |raw|
          line = raw.strip
          if line.include?(BookWriter::PRIVATE_BEGIN)
            section = PRIVATE
            next
          end
          next if line.empty? || line.start_with?("//")

          index += 1
          cost = 1 + ((index * 2_654_435_761 + cost_seed * 7919) % 97)
          approved = (index % 41) != 0 # a deterministic downsizing cut
          rules << RuleSpec.new(
            id: "src-#{section == PRIVATE ? "priv" : "icann"}-#{format("%05d", index)}",
            pattern: line,
            section: section,
            cost: cost,
            approved: approved,
            source: "psl-snapshot#{section == PRIVATE ? ":private" : ":icann"}"
          )
        end

        rules
      end

      def official_corpus_hosts
        return [] unless File.file?(TESTS_PATH)

        hosts = []
        File.readlines(TESTS_PATH).each do |line|
          line = line.strip
          next if line.empty? || line.start_with?("//")
          input, _output = line.split(", ")
          next if input.nil? || input == "null" || input.include?("xn--")

          hosts << eval(input) # rubocop:disable Security/Eval
        end
        hosts
      end

      def build_scenario(rules: nil, include_corpus: true, max_rules: nil, batch_size: 12_000)
        all_rules = rules || load_source_rules
        all_rules = all_rules.first(max_rules) if max_rules

        approved = all_rules.select(&:approved?)
        book_content = BookWriter.render(approved)
        readers = {
          PUBLIC  => Classifier.from_content(book_content, caliber: PUBLIC),
          PRIVATE => Classifier.from_content(book_content, caliber: PRIVATE)
        }

        signoff = []
        batch = []

        add_signed = lambda do |host, caliber|
          receipt = readers[caliber].classify(host)
          signoff << SignOffRow.new(
            host: host,
            caliber: caliber,
            suffix: receipt.suffix,
            domain: receipt.domain,
            registrable: receipt.registrable,
            rule_id: receipt.rule_id,
            source: "demo-signoff"
          )
          batch << host
        end

        if include_corpus
          official_corpus_hosts.each do |host|
            add_signed.call(host, PUBLIC)
            add_signed.call(host, PRIVATE)
          end
        end

        probe_counter = 0
        approved.each do |spec|
          probe_counter += 1
          label = "p#{probe_counter}"

          case spec.kind
          when :normal
            add_signed.call(spec.pattern, spec.section)
            add_signed.call("www.#{spec.pattern}", spec.section)
          when :wildcard
            base = spec.key
            add_signed.call("#{label}.#{base}", spec.section)
            add_signed.call("www.#{label}.#{base}", spec.section)
          when :exception
            add_signed.call(spec.pattern.sub(/\A!/, ""), spec.section)
            add_signed.call("www.#{spec.pattern.sub(/\A!/, "")}", spec.section)
          end

          if signoff.size >= 40_000
            break
          end
        end

        # Raw pre-release batch: verbatim casing / trailing dot variants and
        # extra deep hosts, including names that must remain rejections.
        extra = []
        sample_hosts = batch.uniq
        rng = Random.new(20261211)
        batch_size.times do |i|
          base = sample_hosts[rng.rand(sample_hosts.size)]
          variant =
            case i % 5
            when 0 then base.upcase
            when 1 then "#{base}."
            when 2 then "edge-#{i}.#{base}"
            when 3 then base
            else "#{i}-probe.#{base}"
            end
          extra << variant
        end

        {
          rules: all_rules,
          signoff: signoff,
          batch: (batch + extra).uniq
        }
      end

      def run(out_dir:, **options)
        scenario = build_scenario
        Runner.call(
          rules: scenario[:rules],
          signoff: scenario[:signoff],
          batch: scenario[:batch],
          out_dir: out_dir,
          **options
        )
      end

    end

  end
end
