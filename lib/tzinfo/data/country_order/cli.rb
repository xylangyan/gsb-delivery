# encoding: UTF-8

require 'optparse'
require 'json'
require 'fileutils'

module TZInfo
  module Data
    module CountryOrder
      # Command line entry point.
      #
      #   country_order.rb preview --tzdata DIR --signoff A.json [--signoff B.json]
      #   country_order.rb apply   --tzdata DIR --signoff A.json OUTDIR
      #
      # `preview` writes nothing. It reports which sign-off or union of
      # sign-offs is feasible, how many original row positions change, and
      # which other countries are affected through shared rows.
      #
      # `apply` writes `OUTDIR/PO.zone1970.tab` (the reordered original
      # source, same format and fields) and `OUTDIR/countries.rb` (the
      # compiled index), then reopens the index in a fresh interpreter and
      # verifies every country. With `--index FILE` it replaces that index
      # instead. Files are only moved into place after all checks pass, so a
      # failed run leaves the old index untouched and openable.
      class CLI
        def self.run(argv, out = $stdout, err = $stderr)
          options = {tzdata: nil, index: nil, signoffs: [], format: 'text'}

          parser = OptionParser.new do |opts|
            opts.banner = 'Usage: country_order.rb preview|apply [options]'
            opts.on('--tzdata DIR', 'Extracted tzdata directory (zone1970.tab, iso3166.tab)') {|value| options[:tzdata] = value}
            opts.on('--index FILE', 'Replace this countries index (apply only)') {|value| options[:index] = File.expand_path(value)}
            opts.on('--signoff FILE', 'Sign-off JSON file (repeatable)') {|value| options[:signoffs] << value}
            opts.on('--signoffs FILES', 'Comma-separated sign-off files') {|value| options[:signoffs].concat(value.split(','))}
            opts.on('--json', 'Print JSON') { options[:format] = 'json'}
            opts.on('-h', '--help', 'Show this help') do
              out.puts(opts)
              return 0
            end
          end

          begin
            remaining = parser.parse(argv)
            command = remaining.shift
            unless command == 'preview' || command == 'apply'
              raise OptionParser::InvalidArgument, 'expected preview or apply'
            end
            options[:output] = remaining.shift if command == 'apply'
            raise OptionParser::InvalidArgument, "unexpected arguments: #{remaining.join(' ')}" unless remaining.empty?
            raise OptionParser::MissingArgument, 'apply requires an output directory' if command == 'apply' && !options[:output]
          rescue OptionParser::ParseError => e
            err.puts(e.message)
            err.puts(parser)
            return 2
          end

          begin
            source = load_source(options)
            signoffs = load_signoffs(options)
          rescue SourceError => e
            err.puts(e.message)
            return 1
          end

          command == 'apply' ? apply(source, signoffs, options, out, err) : preview(source, signoffs, options, out)
        end

        def self.load_source(options)
          if options[:tzdata]
            Source.load(options[:tzdata], TZInfo::Data::Indexes::Countries)
          else
            Source.from_index
          end
        end

        def self.load_signoffs(options)
          if options[:signoffs].empty?
            directory = ENV['SIGNOFFS'] || ENV['SIGNOFF_DIR']
            raise SourceError, 'No sign-off files given (use --signoff or set SIGNOFFS)' unless directory

            options[:signoffs] = Dir[File.join(directory, '*.json')].sort
            raise SourceError, "No *.json sign-off files in #{directory}" if options[:signoffs].empty?
          end

          options[:signoffs].map {|path| Signoff.load_file(path)}
        end

        def self.preview(source, signoffs, options, out)
          candidates, failures = Selector.new(Planner.new(source), signoffs).run
          plan = candidates.first

          report = {
            'feasible' => !plan.nil?,
            'selected' => plan && plan.names,
            'moves' => plan && plan.moves,
            'ripple' => plan && plan.ripple,
            'verification' => plan && plan.verification,
            'failures' => failures.map(&:to_h),
            'checks' => {}
          }
          print_report(out, report, options)
          plan ? 0 : 1
        end

        def self.apply(source, signoffs, options, out, err)
          output = File.expand_path(options[:output])
          index_path = options[:index] || File.join(output, 'countries.rb')
          tab_path = File.join(output, 'PO.zone1970.tab')

          auditor = Auditor.new(source, index_path, File.expand_path('../../..', __dir__), tab_path)
          result = auditor.run(signoffs)
          print_report(out, result.report(tab_path), options)
          result.feasible? ? 0 : 1
        rescue SystemCallError => e
          err.puts(e.message)
          1
        end

        def self.print_report(out, report, options)
          if options[:format] == 'json'
            out.puts(JSON.pretty_generate(report))
            return
          end

          unless report['feasible']
            out.puts('no feasible sign-off combination')
            report['failures'].each do |failure|
              line = failure['line'] ? " line #{failure['line']}" : ''
              out.puts("  #{failure['signoff']} #{failure['country']}:#{line} #{failure['reason']}")
            end
            return
          end

          out.puts("accepted #{report['selected'].join('+')}: #{report['moves']} changed row positions")
          unless report['checks'].empty?
            ok = report['checks'].values.count {|check| check['ok']}
            out.puts("reopened index verified for #{ok}/#{report['checks'].length} countries")
            if report['index']
              out.puts("index: #{report['index']}")
              out.puts("source: #{report['tab']}")
            end
          end
          unless report['ripple'].empty?
            out.puts('shared rows changed these other countries:')
            report['ripple'].each {|code, identifiers| out.puts("  #{code}: #{identifiers.join(', ')}")}
          end
        end
      end
    end
  end
end

if $PROGRAM_NAME == __FILE__
  require 'tzinfo/data/country_order'
  exit(TZInfo::Data::CountryOrder::CLI.run(ARGV))
end
