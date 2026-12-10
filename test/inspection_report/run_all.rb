#!/usr/bin/env ruby
# frozen_string_literal: true

# 一次性运行 inspection_report 全部测试：
#   ruby test/inspection_report/run_all.rb
require_relative "test_helper"

Dir[File.join(__dir__, "*_test.rb")].sort.each do |test_file|
  require test_file
end
