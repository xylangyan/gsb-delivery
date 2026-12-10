# frozen_string_literal: true

module Ridgepole
  module Handover
    # Command-line surface. Deliberately separate from ridgepole's own option
    # parser so the existing diff workflow is untouched.
    class CLI
      COMMANDS = %w[status night plan check ledger verify simulate help].freeze

      USAGE = <<~TEXT
        Usage: ridgepole-handover COMMAND [options]

        Commands:
          status                Show catalogue state and tonight's decision
          plan                  Print the ordered actions for a night (no writes)
          night                 Run a night (live, or --offline against a snapshot)
          check                 Read-only preflight of the manifest and catalogue
          ledger                Print or verify the append-only ledger
          simulate              Replay all declared nights offline on a snapshot
          verify                Check ledger integrity and manifest consistency
          help                  Show this message

        Common options:
          -c, --config PATH     Manifest (YAML or JSON)
          -n, --night DATE      Night to evaluate (default: --today)
          -s, --snapshot PATH   Offline catalogue snapshot (JSON)
          -o, --output PATH     Write JSON output to a file
              --state-dir PATH  Override ledger/state directory
              --json            Machine-readable JSON on stdout
              --quiet           Suppress the human summary
      TEXT

      def initialize(argv, stdout: $stdout, stderr: $stderr, today: Date.today)
        @argv = argv.dup
        @stdout = stdout
        @stderr = stderr
        @today = today
      end

      def run
        command = @argv.shift
        return help(0) if command.nil? || %w[help -h --help].include?(command)
        raise Error, "unknown command `#{command}`" unless COMMANDS.include?(command)

        options = parse_options(@argv)
        dispatch(command, options)
      rescue OptionParser::ParseError => error
        @stderr.puts("[ERROR] #{error.message}")
        @stderr.puts(USAGE)
        1
      rescue Handover::Error => error
        @stderr.puts("[ERROR] #{error.message}")
        1
      end

      private

      def dispatch(command, options)
        case command
        when 'status' then status(options)
        when 'plan' then plan(options)
        when 'night' then night(options)
        when 'check' then check(options)
        when 'ledger' then ledger(options)
        when 'simulate' then simulate(options)
        when 'verify' then verify(options)
        else help(1)
        end
      end

      def manifest(options)
        raise Error, 'a manifest is required: -c PATH' unless options[:config]

        @manifest ||= Manifest.load(options[:config])
      end

      def ledger_store(options)
        dir = options[:state_dir] || DefaultPaths.ledger_dir(manifest(options))
        Ledger.new(File.join(dir, 'ledger.jsonl'))
      end

      def active_night(options)
        options[:night] || @today
      end

      def catalog_for(options)
        snapshot = options[:snapshot] ? Snapshot.load(options[:snapshot]) : nil
        observation = Observation.new(manifest(options), connection: options[:snapshot] ? nil : connection_or_nil,
                                                        snapshot: snapshot)
        observation.capture
      end

      def connection_or_nil
        ActiveRecord::Base.connection
      rescue ActiveRecord::ConnectionNotEstablished, ActiveRecord::AdapterNotSpecified => error
        raise Error, "no live connection; pass --snapshot for offline replay (#{error.message})"
      end

      def status(options)
        catalog = catalog_for(options)
        planner = Planner.new(manifest(options), catalog)
        night = active_night(options)
        window = manifest(options).window_for(night)

        payload = {
          'command' => 'status',
          'night' => night.to_s,
          'handover_id' => manifest(options).handover_id,
          'final_night' => manifest(options).final_night.to_s,
          'retirement_not_before' => manifest(options).retirement_not_before.to_s,
          'catalog' => { 'source' => catalog.source, 'digest' => catalog.digest,
                         'captured_at' => catalog.captured_at&.utc&.iso8601 },
          'tables' => planner.plans,
          'window' => window && window_summary(window),
          'decision' => window && planner.window_decision(window, night),
        }

        emit(payload, options)
      end

      def plan(options)
        catalog = catalog_for(options)
        planner = Planner.new(manifest(options), catalog)
        night = active_night(options)
        window = manifest(options).window_for(night)
        raise Error, "no approved window for #{night}" unless window

        decision = planner.window_decision(window, night)
        actions = planner.actions_for(window, night, decision)

        payload = {
          'command' => 'plan',
          'night' => night.to_s,
          'window' => window_summary(window),
          'decision' => decision,
          'tables' => planner.plans,
          'actions' => actions.map(&:to_h),
        }
        emit(payload, options)
      end

      def night(options)
        night = active_night(options)
        catalog = catalog_for(options)
        runner = Runner.new(manifest(options), ledger: ledger_store(options),
                                                connection: options[:snapshot] ? nil : ActiveRecord::Base.connection)
        entry = runner.night(night, catalog: catalog, dry_run: options[:dry_run],
                                     record: !options[:no_record])

        payload = { 'command' => 'night', 'entry' => entry }
        emit(payload, options)
      end

      def check(options)
        catalog = catalog_for(options)
        planner = Planner.new(manifest(options), catalog)

        findings = []
        manifest(options).tables.each_value do |table|
          findings << finding('error', "child table `#{table.child_table}` missing") unless catalog.relation_exists?(table.child_table)
          findings << finding('error', "new parent `#{table.new_parent}` missing") unless catalog.relation_exists?(table.new_parent)
          findings << finding('error', "index `#{table.index['name']}` is INVALID") if catalog.index_exists?(table.index['table'], table.index['name']) && !catalog.index_valid?(table.index['table'], table.index['name'])
        end

        manifest(options).windows.each do |window|
          decision = planner.window_decision(window, window.night)
          next unless decision['outcome'] == 'conflict'

          findings << finding('error', decision.dig('conflict', 'message'))
        end

        payload = {
          'command' => 'check',
          'ok' => findings.none? { |item| item['level'] == 'error' },
          'findings' => findings,
          'manifest_digest' => manifest(options).digest,
        }
        emit(payload, options)
        payload['ok'] ? 0 : 1
      end

      def ledger(options)
        store = ledger_store(options)
        if options[:verify]
          store.verify!
          payload = { 'command' => 'ledger', 'verified' => true, 'records' => store.records.size,
                      'head' => store.head_hash }
        else
          payload = { 'command' => 'ledger', 'records' => store.records,
                      'head' => store.head_hash }
        end
        emit(payload, options)
      end

      def simulate(options)
        catalog = catalog_for(options)
        runner = Runner.new(manifest(options), ledger: ledger_store(options))
        results = []
        manifest(options).sorted_windows.each do |window|
          entry = runner.night(window.night, catalog: catalog, dry_run: true, record: false)
          results << entry
          catalog = runner.final_catalog || Snapshot.parse(entry['after'])
        end
        payload = { 'command' => 'simulate', 'nights' => results }
        emit(payload, options)
      end

      def verify(options)
        store = ledger_store(options)
        store.verify!

        problems = []
        if store.records.empty?
          problems << 'ledger is empty'
        else
          store.records.each do |record|
            next if record['manifest_digest'] == manifest(options).digest

            problems << "record #{record['sequence']} used a different manifest digest"
          end
        end

        payload = { 'command' => 'verify', 'verified' => problems.empty?, 'problems' => problems,
                    'records' => store.records.size }
        emit(payload, options)
        problems.empty? ? 0 : 1
      end

      # --- options ----------------------------------------------------------

      def parse_options(argv)
        options = { dry_run: false, record: true, verify: false }

        OptionParser.new do |opt|
          opt.banner = USAGE
          opt.on('-c', '--config PATH') { |value| options[:config] = value }
          opt.on('-n', '--night DATE') { |value| options[:night] = Date.parse(value) }
          opt.on('-s', '--snapshot PATH') { |value| options[:snapshot] = value }
          opt.on('-o', '--output PATH') { |value| options[:output] = value }
          opt.on('', '--state-dir PATH') { |value| options[:state_dir] = value }
          opt.on('', '--json') { options[:json] = true }
          opt.on('', '--quiet') { options[:quiet] = true }
          opt.on('', '--dry-run') { options[:dry_run] = true }
          opt.on('', '--no-record') { options[:record] = false }
          opt.on('', '--verify-ledger') { options[:verify] = true }
          opt.on('-h', '--help') { options[:help] = true }
        end.parse!(argv)

        options
      end

      # --- rendering --------------------------------------------------------

      def emit(payload, options)
        if options[:output]
          FileUtils.mkdir_p(File.dirname(options[:output]))
          File.write(options[:output], JSON.pretty_generate(payload) + "\n")
        end

        if options[:json]
          @stdout.puts(JSON.pretty_generate(payload))
        elsif !options[:quiet]
          @stdout.puts(Report.human(payload))
        end
        0
      end

      def window_summary(window)
        {
          'id' => window.id,
          'night' => window.night.to_s,
          'verification_slots' => window.verification_slots,
          'sign_off_items' => window.sign_off_items,
          'capacity' => window.capacity,
          'authorizations' => window.authorizations.map do |authorization|
            { 'id' => authorization.id, 'table' => authorization.table,
              'parent' => authorization.parent, 'actions' => authorization.actions }
          end,
        }
      end

      def next_window_night(after)
        manifest(@last_options).sorted_windows.map(&:night).find { |date| date > after }
      end

      def finding(level, message, extra = {})
        { 'level' => level, 'message' => message }.merge(extra)
      end

      def help(code)
        @stdout.puts(USAGE)
        code
      end
    end
  end
end
