#!/usr/bin/env ruby
# frozen_string_literal: true

$LOAD_PATH.unshift File.expand_path('../lib', __dir__)

require 'optparse'
require 'influxdb2/replay'

module InfluxDB2
  module Replay
    # Command line entry point: plan the minimum-byte replay, verify it
    # against a local endpoint driven by the stock gem, and emit manifests.
    class Command
      def initialize(argv)
        @argv = argv
        @live = true
        @in_process = false
        @output_dir = nil
      end

      def call
        archive_path = parse_options
        raise OptionParser::MissingArgument, 'archive path is required' if archive_path.nil?

        archive = Archive.new(archive_path)
        plan = Planner.new(archive).plan

        execution = run_live(archive, plan) if @live
        output_dir = @output_dir || File.join(File.dirname(archive_path), 'replay-output')
        Report.new(archive: archive, plan: plan, execution: execution).write(output_dir)
        print_console_summary(archive, plan, execution, output_dir)
        plan.feasible && plan.within_budget? ? 0 : 2
      end

      private

      def parse_options
        parser = OptionParser.new do |opts|
          opts.banner = 'Usage: replay.rb [options] ARCHIVE.json'
          opts.on('-o', '--output DIR', 'directory for manifests and kept bodies') { |dir| @output_dir = dir }
          opts.on('--[no-]live', 'replay through a local endpoint (default: on)') { |flag| @live = flag }
          opts.on('--in-process', 'use the WebMock in-process transport instead of a TCP server') do
            @in_process = true
          end
          opts.on('-h', '--help') { puts opts; exit 0 }
        end
        parser.parse(@argv).first
      end

      def run_live(archive, plan)
        if @in_process
          require 'influxdb2/replay/web_mock_transport'
          return WebMockTransport.run(plan, archive)
        end

        run_socket_transport(archive, plan)
      rescue Errno::EPERM, Errno::EACCES => error
        warn "TCP bind unavailable (#{error.class}: #{error.message}); falling back to the in-process transport"
        require 'influxdb2/replay/web_mock_transport'
        WebMockTransport.run(plan, archive)
      end

      def run_socket_transport(archive, plan)
        resolver = ShardResolver.new(archive.shard_boundaries)
        server = ReplayServer.new(resolver: resolver).start
        begin
          Runner.new(server_url: server.url).run(plan, archive)
        ensure
          server.stop
        end
      end

      def print_console_summary(archive, plan, execution, output_dir)
        feasible = plan.feasible && plan.within_budget?
        puts "feasible=#{feasible} kept=#{plan.kept_batches.length} " \
             "dropped=#{plan.dropped_batches.length} bytes=#{plan.total_bytes} " \
             "budget=#{archive.byte_budget.inspect}"
        puts "output=#{output_dir}"
        if execution
          puts "live_facts_hold=#{execution.all_facts_hold?} " \
               "write_errors=#{execution.write_errors.length}"
        end
        return if feasible

        plan.affected.each { |position| puts "affected: #{position[:kind]} #{position[:label]} #{position[:detail]}" }
      end
    end
  end
end

exit InfluxDB2::Replay::Command.new(ARGV).call
