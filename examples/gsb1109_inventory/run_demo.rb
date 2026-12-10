#!/usr/bin/env ruby
# frozen_string_literal: true

# Builds the GSB1109-PERSONAL-62448 canonical scenario (甲册 1900 / 乙册 1904,
# dispatch register, first change order and the second-round sign-off) under this
# example directory and runs the Creek reconciliation pipeline end to end.
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby examples/gsb1109_inventory/run_demo.rb
#
# Then reopen the produced volume with Creek:
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby -e 'require "creek"; \
#     b=Creek::Book.new("examples/gsb1109_inventory/out/核对卷.xlsx"); p b.sheets.map(&:name)'

require 'json'
require 'fileutils'

workspace = File.expand_path('../..', __dir__)
$LOAD_PATH.unshift(File.join(workspace, 'lib')) unless $LOAD_PATH.include?(File.join(workspace, 'lib'))

require 'creek/reconciliation'
require File.join(workspace, 'spec', 'support', 'gsb_scenario')

example_dir = __dir__
scenario = GsbScenario.build(example_dir)

relative_job = {
  case_id: 'GSB1109-PERSONAL-62448',
  title: '库存盘点两版差异核对卷（甲1900/乙1904）',
  jia: 'data/甲册-库存盘点-1900.xlsx',
  yi: 'data/乙册-库存盘点-1904-新版.xlsx',
  register: 'data/发件登记.csv',
  changes: ['data/变动单-第一轮.csv'],
  signoffs: ['data/签收记录-第二轮.csv'],
  out: 'out/核对卷.xlsx',
  json: 'out/核对卷.json'
}
job_path = File.join(example_dir, 'job.json')
File.write(job_path, JSON.pretty_generate(relative_job), encoding: 'UTF-8')

volume = Creek::Reconciliation.run_job(job_path)

puts '=== 第一轮（第一次出件）==='
volume.first_round.findings.each do |finding|
  puts "#{finding.record_id} #{finding.status}: #{finding.summary}"
end
puts '=== 第二轮（修订卷）差异 ==='
volume.revision_diff.each do |diff|
  puts "#{diff[:record_id]}: #{diff[:first_status]} -> #{diff[:revision_status]} " \
       "(status_changed=#{diff[:status_changed]}, evidence_changed=#{diff[:evidence_changed]})"
end
puts "核对卷: #{volume.job.out_path}"
puts "侧车:   #{volume.job.json_path}"
