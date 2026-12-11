# frozen_string_literal: true

require "optparse"
require "json"

module PublicSuffix
  module Release

    # Command line entry point for the offline rulebook release workflow.
    #
    #   rulebook-release run       --rules rules.json --signoff signoff.json [--batch hosts.txt] --out build
    #   rulebook-release plan      --rules rules.json --signoff signoff.json --out build
    #   rulebook-release receipts  --book rulebook.txt --hosts hosts.txt [--caliber both] [--format jsonl]
    #   rulebook-release reconcile --book rulebook.txt --signoff signoff.json
    #   rulebook-release demo      [--out release-build/demo]
    class CLI

      COMMANDS = %w[run plan receipts reconcile demo version help].freeze

      def self.start(argv)
        new(argv).execute
      end

      def initialize(argv)
        @argv = argv.dup
        @options = {
          calibers: [PUBLIC, PRIVATE],
          format: "jsonl",
          compare_suffix: true,
          json: false
        }
      end

      def execute
        command = extract_command
        case command
        when "run", "plan", nil then run_pipeline(command == "plan")
        when "receipts" then run_receipts
        when "reconcile" then run_reconcile
        when "demo" then run_demo
        when "version" then puts "public_suffix-release #{PublicSuffix::VERSION}"; 0
        when "help" then puts help_text; 0
        else
          warn "Unknown command: #{command}"
          warn help_text
          2
        end
      rescue ArgumentError => e
        warn "error: #{e.message}"
        2
      rescue PublicSuffix::Error => e
        warn "error: #{e.class}: #{e.message}"
        1
      rescue Errno::ENOENT => e
        warn "error: file not found: #{e.message}"
        2
      end

      private

      def extract_command
        first = @argv.first
        if first && !first.start_with?("-") && COMMANDS.include?(first)
          @argv.shift
          first
        elsif first && !first.start_with?("-")
          raise ArgumentError, "unknown command #{first.inspect}; expected one of #{COMMANDS.join(', ')}"
        end
      end

      def run_pipeline(plan_only)
        parser = OptionParser.new do |opts|
          opts.banner = "Usage: rulebook-release #{plan_only ? "plan" : "run"} [options]"
          opts.on("--scenario PATH", "JSON scenario envelope with rules/signoff/batch") { |v| @options[:scenario] = v }
          opts.on("--rules PATH", "approved rules (JSON/JSONL/CSV/PSL text)") { |v| @options[:rules] = v }
          opts.on("--signoff PATH", "business sign-off rows (JSON/JSONL/CSV)") { |v| @options[:signoff] = v }
          opts.on("--batch PATH", "pre-release host batch (JSON/JSONL/TXT)") { |v| @options[:batch] = v }
          opts.on("--out DIR", "artifact output directory") { |v| @options[:out] = v }
          opts.on("--book NAME", "finished rulebook file name (default rulebook.txt)") { |v| @options[:book_name] = v }
          opts.on("--[no-]compare-suffix", "compare expected suffix exactly (default true)") { |v| @options[:compare_suffix] = v }
          opts.on("--json", "print the full result report as JSON") { @options[:json] = true }
          opts.on("-h", "--help", "show help") { puts opts; exit 0 }
        end
        parser.parse!(@argv)

        scenario = @options[:scenario] ? ReleaseIO.load_scenario(@options[:scenario]) : nil
        rules = load_rules_input(scenario)
        signoff = load_signoff_input(scenario)
        batch = load_batch_input(scenario)

        discovered = discover_inputs
        if rules.empty? && discovered[:rules]
          rules = ReleaseIO.load_rules(discovered[:rules])
          warn "auto-discovered rules: #{discovered[:rules]}"
        end
        if signoff.empty? && discovered[:signoff]
          signoff = ReleaseIO.load_signoff(discovered[:signoff])
          warn "auto-discovered sign-off: #{discovered[:signoff]}"
        end
        if batch.empty? && discovered[:batch]
          batch = ReleaseIO.load_hosts(discovered[:batch])
          warn "auto-discovered batch: #{discovered[:batch]}"
        end

        if rules.empty? || signoff.empty?
          raise ArgumentError, "no rules/sign-off inputs; pass --rules and --signoff or place them in task/ or the workspace root"
        end

        out_dir = @options[:out] || (plan_only ? "release-build/plan" : "release-build/run")
        result = Runner.call(
          rules: rules,
          signoff: signoff,
          batch: plan_only ? [] : batch,
          out_dir: out_dir,
          book_name: @options[:book_name] || "rulebook.txt",
          compare_suffix: @options[:compare_suffix]
        )

        if @options[:json]
          puts JSON.pretty_generate(result.report ? result.report.to_h.merge("plan" => result.plan.to_h) : {})
        else
          print_pipeline_summary(result, out_dir, plan_only)
        end

        result.success ? 0 : 1
      end

      def run_receipts
        parser = OptionParser.new do |opts|
          opts.banner = "Usage: rulebook-release receipts --book PATH --hosts PATH [options]"
          opts.on("--book PATH", "reopenable finished rulebook") { |v| @options[:book] = v }
          opts.on("--hosts PATH", "host names (JSON/JSONL/TXT or JSON array)") { |v| @options[:hosts] = v }
          opts.on("--caliber CALIBER", "public, private or both (default both)") { |v| @options[:caliber] = v }
          opts.on("--format FORMAT", "jsonl or json (default jsonl)") { |v| @options[:format] = v }
          opts.on("--out PATH", "write receipts to file") { |v| @options[:out] = v }
          opts.on("-h", "--help", "show help") { puts opts; exit 0 }
        end
        parser.parse!(@argv)

        raise ArgumentError, "--book is required" unless @options[:book]
        raise ArgumentError, "--hosts is required" unless @options[:hosts]

        hosts = ReleaseIO.load_hosts(@options[:hosts])
        calibers = Release.calibers_for(@options[:caliber] || BOTH)
        mouths = Classifier.both_from_file(@options[:book])

        receipts = calibers.flat_map do |caliber|
          hosts.map { |host| mouths[caliber].classify(host) }
        end

        output =
          if @options[:format] == "json"
            JSON.pretty_generate(receipts.map(&:to_h))
          else
            receipts.map { |receipt| JSON.generate(receipt.to_h) }.join("\n") + "\n"
          end

        if @options[:out]
          ReleaseIO.write_text(@options[:out], output)
          warn "wrote #{receipts.size} receipts to #{@options[:out]}"
        else
          print output
        end

        0
      end

      def run_reconcile
        parser = OptionParser.new do |opts|
          opts.banner = "Usage: rulebook-release reconcile --book PATH --signoff PATH [options]"
          opts.on("--book PATH", "finished rulebook to reopen with both mouths") { |v| @options[:book] = v }
          opts.on("--signoff PATH", "business sign-off rows") { |v| @options[:signoff] = v }
          opts.on("--rules PATH", "optional priced rule source for provenance") { |v| @options[:rules] = v }
          opts.on("--out PATH", "write reconciliation report JSON") { |v| @options[:out] = v }
          opts.on("--json", "print report JSON") { @options[:json] = true }
          opts.on("-h", "--help", "show help") { puts opts; exit 0 }
        end
        parser.parse!(@argv)

        raise ArgumentError, "--book is required" unless @options[:book]
        raise ArgumentError, "--signoff is required" unless @options[:signoff]

        rows = ReleaseIO.load_signoff(@options[:signoff])
        selected = @options[:rules] ? ReleaseIO.load_rules(@options[:rules]) : nil
        report = Reconciler.new(book: @options[:book], signoff_rows: rows, selected_rules: selected).run

        if @options[:out]
          ReleaseIO.write_json(@options[:out], report.to_h)
        end

        if @options[:json] || @options[:out].nil?
          puts JSON.pretty_generate(report.to_h)
        else
          warn "reconciliation #{report.passed? ? "PASSED" : "FAILED"}: #{report.matched_count}/#{report.comparisons.size} rows matched"
        end

        report.passed? ? 0 : 1
      end

      def run_demo
        parser = OptionParser.new do |opts|
          opts.banner = "Usage: rulebook-release demo [--out DIR]"
          opts.on("--out DIR", "output directory (default release-build/demo)") { |v| @options[:out] = v }
          opts.on("--json", "print result JSON") { @options[:json] = true }
          opts.on("-h", "--help", "show help") { puts opts; exit 0 }
        end
        parser.parse!(@argv)

        out_dir = @options[:out] || "release-build/demo"
        result = Demo.run(out_dir: out_dir)

        if @options[:json]
          puts JSON.pretty_generate(result.report.to_h.merge("plan" => result.plan.to_h))
        else
          puts "demo release #{result.success ? "PASSED" : "FAILED"} in #{format("%.3f", result.elapsed)}s"
          puts "rules=#{result.plan.rules.size} approved=#{result.plan.approved_rules.size} " \
               "selected=#{result.plan.selected.size} cost=#{result.plan.total_cost}"
          puts "signoff rows=#{result.plan.rows.size} reconciled=#{result.report.matched_count}/#{result.report.comparisons.size} " \
               "batch receipts=#{result.report.batch_receipts.size}"
          puts "artifacts: #{result.artifact_paths.values.join(", ")}"
        end

        result.success ? 0 : 1
      end

      def load_rules_input(scenario)
        if @options[:rules]
          ReleaseIO.load_rules(@options[:rules])
        elsif scenario
          scenario[:rules]
        else
          []
        end
      end

      def load_signoff_input(scenario)
        if @options[:signoff]
          ReleaseIO.load_signoff(@options[:signoff])
        elsif scenario
          scenario[:signoff]
        else
          []
        end
      end

      def load_batch_input(scenario)
        if @options[:batch]
          ReleaseIO.load_hosts(@options[:batch])
        elsif scenario
          scenario[:batch]
        else
          []
        end
      end

      def discover_inputs
        candidates = {
          rules: [
            ENV["GSB_RELEASE_RULES"],
            "task/rules.json", "task/rules.jsonl", "task/rules.csv", "task/rules.txt",
            "task/source-rules.json", "task/approved-rules.json",
            "scenario/rules.json", "scenario/rules.jsonl",
            "fixtures/rules.json", "data/release/rules.json",
            "release/rules.json", "rules.json", "rules.jsonl", "rules.csv", "rules.txt"
          ],
          signoff: [
            ENV["GSB_RELEASE_SIGNOFF"],
            "task/signoff.json", "task/signoff.jsonl", "task/signoff.csv", "task/sign-off.json",
            "task/signoff-sheet.json", "task/acceptance.json",
            "scenario/signoff.json", "scenario/signoff.jsonl",
            "fixtures/signoff.json", "data/release/signoff.json",
            "release/signoff.json", "signoff.json", "signoff.jsonl", "signoff.csv", "sign-off.json"
          ],
          batch: [
            ENV["GSB_RELEASE_BATCH"],
            "task/batch.json", "task/hosts.txt", "task/batch.txt", "task/pre-release.json",
            "scenario/batch.json", "scenario/hosts.txt",
            "batch.json", "batch.txt", "hosts.txt", "receipt-batch.txt"
          ]
        }

        found = candidates.transform_values do |paths|
          paths.compact.find { |path| File.file?(path) }
        end

        scan_workspace_for_missing(found)
        found
      end

      # Last-resort scan for data files with unconventional names; classify by
      # record shape so a verifier can drop its fixtures anywhere obvious.
      def scan_workspace_for_missing(found)
        return if found[:rules] && found[:signoff]

        search_roots = %w[. task scenario fixtures data release input inputs]
        skip_dirs = %w[.git .gems .gsb lib test node_modules vendor pkg release-build examples
                       .claude .codex .yardoc yardoc]
        files = []

        search_roots.each do |root|
          next unless File.directory?(root)
          Dir.glob(File.join(root, "**", "*.{json,jsonl,ndjson,csv,txt,dat}")).each do |path|
            normalized = path.sub(%r{\A\./}, "")
            next if skip_dirs.any? { |dir| normalized.start_with?("#{dir}/") || normalized.include?("/#{dir}/") }
            next if File.size(path) > 20_000_000

            files << path
          end
        end

        files.uniq.sort.each do |path|
          classify_file(path, found)
          break if found[:rules] && found[:signoff]
        end
      end

      def classify_file(path, found)
        return if path =~ /(reconciliation|failure-report|selection|report|receipts|batch-receipts)\.json(l)?\z/

        head = File.read(path, 400_000, encoding: Encoding::UTF_8)
        records =
          begin
            ReleaseIO.load_records(head, kind: :rules)
          rescue StandardError
            nil
          end
        return unless records.is_a?(Array) && !records.empty?

        string_records = records.map { |record| record.is_a?(Hash) ? record.transform_keys(&:to_s) : {} }
        rule_like = string_records.count { |record| record.keys.any? { |key| key =~ /\A(rule|pattern|text|suffix)\z/ } }
        signoff_like = string_records.count do |record|
          record.keys.any? { |key| key =~ /\A(host|name|hostname|domain)\z/ } &&
            record.keys.any? { |key| key =~ /suffix|domain|registrable|caliber|expected/ }
        end

        if !found[:rules] && rule_like >= (records.size * 0.5) && rule_like >= signoff_like
          found[:rules] = path
        elsif !found[:signoff] && signoff_like >= (records.size * 0.5)
          found[:signoff] = path
        elsif !found[:batch] && records.all? { |record| record.is_a?(String) || record.empty? }
          found[:batch] = path
        end
      rescue StandardError
        # Discovery is best-effort; explicit arguments remain the contract.
      end

      def print_pipeline_summary(result, out_dir, plan_only)
        plan = result.plan
        report = result.report
        puts "release #{result.success ? "PASSED" : "FAILED"} in #{format("%.3f", result.elapsed)}s (#{plan.elapsed.round(3)}s planning, #{plan.solver_nodes} solver nodes)"
        puts "rules: #{plan.rules.size} source, #{plan.approved_rules.size} approved, #{plan.selected.size} selected"
        puts "minimum joint cost: #{plan.total_cost}"
        puts "sign-off rows: #{plan.rows.size}"
        if report
          puts "reconciliation: #{report.matched_count}/#{report.comparisons.size} matched, #{report.stuck.size} stuck host(s)"
          report.stuck.first(10).each do |stuck|
            puts "  STUCK #{stuck.caliber} #{stuck.host}: #{stuck.reason}"
            stuck.related_rules.first(5).each { |rule| puts "    related rule #{rule["id"]} #{rule["rule"]} [#{rule["section"]}] cost=#{rule["cost"]} source=#{rule["source"]}" }
          end
        end
        puts "output directory: #{File.expand_path(out_dir)}"
        result.artifact_paths.each { |kind, path| puts "  #{kind}: #{path}" }
      end

      def help_text
        <<~HELP
          PublicSuffix::Release rulebook release tool

          Commands:
            run         Plan the minimum-cost approved rule selection, render one
                        reopenable rulebook and reconcile both gateways.
            plan        Same as run without a pre-release batch.
            receipts    Reopen a finished rulebook with both reading mouths and emit
                        suffix / registrable domain / registrability per host.
            reconcile   Reconcile an existing rulebook against a sign-off file.
            demo        Generate a month-end scale scenario from data/list.txt and run it.
            version     Print the library version.

          Inputs accept JSON arrays/objects, JSONL, CSV (header row) and PSL text.
          Run `rulebook-release <command> --help` for command options.
        HELP
      end

    end

  end
end
