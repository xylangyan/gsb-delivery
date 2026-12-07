#!/usr/bin/env ruby
# frozen_string_literal: true

# Runs the dispatch desk test suite with the GSB bundle:
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby dispatch/run_tests.rb

require_relative "test/test_helper"

test_dir = File.join(__dir__, "test")
Dir[File.join(test_dir, "*_test.rb")].sort.each { |file| require file }
