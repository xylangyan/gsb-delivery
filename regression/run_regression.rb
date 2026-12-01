#!/usr/bin/env ruby
# frozen_string_literal: true
#
# Offline regression entry point for GSB1109-PERSONAL-43888.
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby regression/run_regression.rb
#
# Writes regression/results/trace.json and regression/results/frozen-baseline.md.
# Exit status is 0 when the harness itself ran and artifacts were written;
# pass --strict to exit non-zero when any spec expectation is red (the
# post-upgrade gate).

require_relative 'lib/suite'
require_relative 'lib/report'

strict = ARGV.include?('--strict')

result = GsbRegression::Suite.new.run
results_dir = File.join(GsbRegression::REPO_ROOT, 'regression', 'results')
paths = GsbRegression::Report.write_artifacts!(result, results_dir)
GsbRegression::Report.print_console(result, paths)

if strict
  spec_failures = result[:checks].count { |check| check[:status] == 'fail' }
  if spec_failures.positive?
    warn "--strict: #{spec_failures} expectation check(s) failed."
    exit 1
  end
end

exit 0
