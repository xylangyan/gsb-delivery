# frozen_string_literal: true

require 'optparse'

require_relative '../reconcile'
require_relative 'renderer'

module Fugit
  module Reconcile

    # Command line entry point for local reconciliation.
    #
    #   fugit-reconcile SPEC.json [--format text|json] [--output PATH]
    #   cat SPEC.json | fugit-reconcile - [--format json]
    #
    # The spec schema is documented in examples/reconcile/README.md.
    class CLI

      FORMATS = %w[ text json ].freeze

      def self.run(argv, stdout = $stdout, stderr = $stderr)

        new(stdout, stderr).run(argv)
      end

      def initialize(stdout, stderr)

        @stdout = stdout
        @stderr = stderr
      end

      def run(argv)

        opts = parse_options(argv)

        input =
          if opts[:path] && opts[:path] != '-'
            File.read(opts[:path])
          else
            $stdin.read
          end

        report = Fugit::Reconcile.reconcile(input)

        output =
          case opts[:format]
          when 'json' then report.to_json
          when 'text' then report.render_text
          else raise SpecError, "unknown format #{opts[:format].inspect}"
          end

        if opts[:output]
          File.write(opts[:output], output + "\n")
        else
          @stdout.puts(output)
          @stdout.puts if opts[:format] == 'json' # trailing spacing is harmless
        end

        0
      rescue Fugit::Reconcile::SpecError => e
        @stderr.puts "核账输入错误: #{e.message}"
        2
      rescue Fugit::Reconcile::Error => e
        @stderr.puts "核账失败: #{e.class}: #{e.message}"
        1
      rescue StandardError => e
        @stderr.puts "核账异常: #{e.class}: #{e.message}"
        @stderr.puts e.backtrace.first(8).join("\n") if ENV['RECONCILE_DEBUG']
        1
      end

      private

      def parse_options(argv)

        opts = { format: 'text', path: nil, output: nil }

        parser = OptionParser.new do |p|
          p.banner = 'Usage: fugit-reconcile SPEC.json [options]'
          p.version = "fugit-reconcile #{Fugit::VERSION}"

          p.on('-f', '--format FORMAT', FORMATS,
               'Output format: text (Chinese report, default) or json') do |f|
            opts[:format] = f
          end
          p.on('--json', 'Shorthand for --format json') { opts[:format] = 'json' }
          p.on('--text', 'Shorthand for --format text') { opts[:format] = 'text' }
          p.on('-o', '--output PATH', 'Write the report to PATH instead of stdout') do |path|
            opts[:output] = path
          end
          p.on('-h', '--help', 'Show this help') do
            @stdout.puts(p)
            exit 0
          end
        end

        rest = parser.parse!(argv)
        opts[:path] = rest.first || '-'
        opts
      end
    end
  end
end
