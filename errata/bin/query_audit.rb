# frozen_string_literal: true

# Query an audit index by erratum id, original record position and/or original
# field occurrence, showing before/after values and bytes.
#
# Usage:
#   ruby bin/query_audit.rb <audit.json> [--erratum X] [--position 1234]
#                                        [--field-occurrence 2]
require_relative "../lib/errata"
require "optparse"

options = {}
parser = OptionParser.new do |opts|
  opts.on("--erratum ID") { |v| options[:erratum] = v }
  opts.on("--position INT", Integer) { |v| options[:position] = v }
  opts.on("--field-occurrence INT", Integer) { |v| options[:field_occurrence] = v }
end
parser.parse!(ARGV)
raise "audit path required" if ARGV.empty?

doc = JSON.parse(File.read(ARGV.fetch(0)))
entries = doc.fetch("entries")
filtered = entries.select do |entry|
  (options[:erratum].nil? || entry["erratum_id"] == options[:erratum]) &&
    (options[:position].nil? || entry["record_position"] == options[:position]) &&
    (options[:field_occurrence].nil? || entry["field_occurrence"] == options[:field_occurrence])
end

puts "output sha256: #{doc.fetch('sha256_output')}"
filtered.each do |entry|
  puts [
    entry["erratum_id"],
    "record##{entry['record_index']}@#{entry['record_position']}",
    "#{entry['field_tag']}##{entry['field_occurrence']}$#{entry['subfield_code']}##{entry['subfield_occurrence']}",
    "#{entry['before_utf8'].inspect}(#{entry['before_hex']})",
    "->",
    "#{entry['after_utf8'].inspect}(#{entry['after_hex']})",
    "len #{entry['record_length_before']}->#{entry['record_length_after']}"
  ].join(" ")
end
