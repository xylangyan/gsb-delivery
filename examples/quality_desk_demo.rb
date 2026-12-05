#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end walkthrough of the quality desk scenario from the specification.
# Run: ruby examples/quality_desk_demo.rb

require_relative '../lib/rollfill'

include Rollfill

def heading(text)
  puts "\n== #{text} =="
end

def show(desk, rows)
  rows.each do |row|
    cell = desk.cell(row)
    puts format('  row %d: %s', row, cell.nil? ? 'missing' : cell)
  end
end

desk = Desk.new('delivery_column')

# Original observations stored separately from fill tickets.
{1 => 8, 3 => 8, 5 => 4}.each { |row, value| desk.add_observation(row, value) }
[0, 2, 4].each { |row| desk.add_missing_range(row, row) }

jia = FillOrder.new(:jia, FillOrder::FORWARD, 0, 2)
yi = FillOrder.new(:yi, FillOrder::BACKWARD, 2, 4)
bing = FillOrder.new(:bing, FillOrder::BACKWARD, 3, 5)

heading 'Both tickets approved on time'
desk.approve(jia)
desk.approve(yi)
show(desk, 0..5)
puts "  row 2 lineage: #{desk.lineage(2).to_h}"
puts "  row 4 lineage: #{desk.lineage(4).to_h}"

version_both = desk.ledger.events.size

heading 'Withdraw jia; yi remains valid'
desk.withdraw(:jia)
show(desk, 0..5)
puts '  changed rows vs the previous version:'
desk.diff(0..5, from_seq: version_both).each do |change|
  puts "    row #{change.row} [#{change.kind}]"
end

heading 'Bing arrives later and cannot replace the existing zero'
desk.approve(bing)
show(desk, 3..5)
puts "  row 4 still carries yi's evidence: #{desk.cell(4)}"

heading 'Control: genuine observed zero vs the manufactured zero'
control = Desk.new('control_column')
{1 => 8, 3 => 8, 4 => 0, 5 => 4}.each { |row, value| control.add_observation(row, value) }
control.approve(yi)
puts "  manufactured: #{desk.cell(4).origin}"
puts "  observed:     #{control.cell(4).origin}"
puts "  equal values, equal origins? #{desk.cell(4).value == control.cell(4).value &&
  desk.cell(4).origin == control.cell(4).origin}"

heading 'Daru single-shot cross check of yi'
puts "  yi matches Daru: #{desk.verify_ticket(:yi)}"

heading 'Archived event ledger (append-only JSON)'
puts JSON.pretty_generate(JSON.parse(desk.ledger.to_json))
