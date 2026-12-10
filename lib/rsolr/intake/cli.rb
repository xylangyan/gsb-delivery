# frozen_string_literal: true

require 'optparse'
require 'json'

module RSolr
  module Intake
    # Command line entry point:
    #   intake-desk validate [--spec PATH]
    #   intake-desk plan --profile original|expanded [--spec PATH]
    #   intake-desk run [--spec PATH] [--out DIR]
    module CLI
      module_function

      def start(argv)
        command = argv.shift || 'run'
        options = { spec: DEFAULT_SPEC, out: DEFAULT_OUT, profile: 'expanded' }

        parser = OptionParser.new do |opts|
          opts.banner = 'Usage: intake-desk <validate|plan|run> [options]'
          opts.on('--spec PATH', 'Batch specification JSON') { |path| options[:spec] = path }
          opts.on('--out DIR', 'Artifact output directory (run)') { |path| options[:out] = path }
          opts.on('--profile ID', 'Capacity profile for plan (original|expanded)') { |id| options[:profile] = id }
          opts.on('-h', '--help', 'Show help') { puts opts; return 0 }
        end

        parser.parse!(argv)

        case command
        when 'validate'
          validate(options)
        when 'plan'
          plan(options)
        when 'run'
          run(options)
        when '-h', '--help', 'help'
          puts parser.help
          0
        else
          warn "unknown command: #{command}"
          warn parser.help
          2
        end
      rescue StandardError => e
          warn "intake-desk: #{e.class}: #{e.message}"
          warn e.backtrace.first(5).join("\n") if ENV['INTAKE_DEBUG']
          1
      end

      def load_spec(options)
        raise ArgumentError, "spec not found: #{options[:spec]}" unless File.file?(options[:spec])

        BatchSpec.load(options[:spec])
      end

      def validate(options)
        spec = load_spec(options)
        puts ::JSON.pretty_generate(
          batch_id: spec.batch_id,
          budget: spec.budget,
          profiles: spec.profiles.values.map(&:to_h),
          keys: spec.catalog.keys.map do |key|
            { key: key, tiers: spec.catalog.tiers_for(key).map(&:to_h) }
          end,
          tickets: spec.tickets.map { |ticket| { id: ticket.id, pairs: ticket.pairs, counts: ticket.key_counts } }
        )
        0
      end

      def plan(options)
        spec = load_spec(options)
        result = Planner.new(spec).plan(options[:profile])
        puts ::JSON.pretty_generate(result.to_h.merge(batch_id: spec.batch_id))
        result.submittable ? 0 : 1
      end

      def run(options)
        spec = load_spec(options)
        bundle = Runner.new(spec).call
        written = Report.new(bundle, options[:out]).write!

        answer = bundle[:answer]
        puts "intake-desk: batch #{spec.batch_id} artifacts -> #{File.expand_path(options[:out])}"
        puts "  original capacity : submittable=#{answer[:original_capacity][:submittable_common_batch]} " \
             "required_cost=#{answer[:original_capacity][:minimum_required_cost]} " \
             "budget=#{spec.budget} overage=#{answer[:original_capacity][:budget_overage]}"
        puts "  expanded capacity : submittable=#{answer[:expanded_capacity][:submittable_common_batch]} " \
             "minimum_cost=#{answer[:expanded_capacity][:minimum_cost]} " \
             "accepted=#{bundle[:runs][:expanded][:receipts].count { |receipt| receipt['status'] == 'accepted' }}/" \
             "#{bundle[:runs][:expanded][:receipts].size}"
        puts "  files: #{written.size} written"
        0
      end
    end
  end
end
