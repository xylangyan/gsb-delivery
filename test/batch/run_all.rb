#!/usr/bin/env ruby
# Runs every Test::Unit file in test/batch in a single process:
#   bundle exec ruby -Ilib test/batch/run_all.rb
require 'test/unit'

Dir[File.join(__dir__, 'tc_*.rb')].sort.each do |test_file|
  require test_file
end
