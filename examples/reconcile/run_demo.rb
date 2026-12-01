#!/usr/bin/env ruby
# frozen_string_literal: true

# Runs every sample scenario in examples/reconcile/scenarios through the
# local reconciliation entry point and prints the Chinese text report.
#
#   GEM_HOME=.gems/ruby/4.0.0 ruby examples/reconcile/run_demo.rb
#
$LOAD_PATH.unshift(File.expand_path('../../lib', __dir__))

require 'fugit'

scenario_dir = File.expand_path('scenarios', __dir__)
files = Dir[File.join(scenario_dir, '*.json')].sort

if files.empty?
  warn "no scenarios found under #{scenario_dir}"
  exit 1
end

files.each do |path|
  puts "\n#{'#' * 78}"
  puts "# 场景: #{File.basename(path)}"
  puts '#' * 78
  report = Fugit::Reconcile.reconcile(File.read(path))
  puts report.render_text
end
