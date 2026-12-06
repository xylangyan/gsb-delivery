#!/usr/bin/env ruby
# Prints the acceptance conclusion for GSB1109-PERSONAL-60110 from the
# archived union-library responses in test/catalog/fixtures.
#
# Run: bundle exec ruby -Ilib test/catalog/acceptance.rb

require 'json'
require 'oai/catalog'

fixtures = File.expand_path('fixtures', __dir__)
archive = JSON.parse(File.read(File.join(fixtures, 'archive.json')))

ledger = OAI::Catalog::Ledger.new
archive['pages'].each { |manifest| ledger.ingest_page(manifest, base_dir: fixtures) }
archive['attestations'].each { |manifest| ledger.ingest_attestation(manifest) }

puts ledger.report

puts
puts 'Machine-readable summary'
ledger.entries.each do |entry|
  location = if entry.evidence.is_a?(OAI::Catalog::Observation)
               "#{entry.evidence.path}:#{entry.evidence.line}:#{entry.evidence.column}"
             end
  puts [entry.library, entry.set_spec, entry.metadata_prefix, entry.identifier,
        entry.generation, entry.status, location].compact.join("\t")
end
