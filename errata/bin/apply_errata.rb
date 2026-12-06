# frozen_string_literal: true

# Usage:
#   ruby bin/apply_errata.rb <tape.mrc> <manifest.json> <out.mrc> <audit.json>
#
# Re-lays a copy of the tape through the same record framing as MARC::Reader,
# applies the approved sheet and writes an audit index. Exits non-zero with the
# full list of rejected combinations when no variant choice satisfies the
# signed layout (for example a directory length slot that would overflow).
require_relative "../lib/errata"

if ARGV.length != 4
  warn "usage: #{$PROGRAM_NAME} <tape.mrc> <manifest.json> <out.mrc> <audit.json>"
  exit 2
end

input, manifest, output, audit = ARGV
begin
  job = Errata::Job.run(input, manifest, output, audit)
  puts "wrote #{output}"
  puts "sha256 #{job.output_digest}"
  job.outcome.choices.each do |id, index|
    puts "erratum #{id}: variant##{index}"
  end
rescue Errata::NoFeasibleChoice => e
  warn e.message
  exit 1
end
