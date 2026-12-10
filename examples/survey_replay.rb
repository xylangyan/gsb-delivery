# Local, network-free replay of a coastal survey dossier.
#
# Run with:
#   bundle exec ruby -Ilib examples/survey_replay.rb
#
# A dossier (JSON, see test/fixtures/survey/coastal_dossier.json) collects:
#   devices      - device generations, each reducing bearings with its own
#                  calibration (:linear or :spherical)
#   origins      - candidate origin registrations per displayed place;
#                  several registrations may share identical coordinates
#   journals     - daily journals of receipts whose direction is only an
#                  eight-way compass point (optionally with a back-look)
#   route        - ordered legs of the whole trip, including revisits and
#                  the closed loop
#   frozen_ledger- historical results of large independent rolls, which the
#                  audit must not reduce again
#   corrections  - later place corrections affecting only a short segment

require "geocoder"
require "json"

dossier_path = File.join("test", "fixtures", "survey", "coastal_dossier.json")
dossier = Geocoder::Survey::Dossier.load_file(dossier_path)

# Native replay before any correction.
pre = dossier.audit!("pre-correction")
puts "native feasible?      #{pre.feasible?}"
puts "each journal holds?   #{pre.journal_status.map { |j| [j[:journal], j[:explainable]] }.inspect}"
if pre.witness
  puts "conflicting receipts: #{pre.witness.core_receipt_ids.inspect}"
  puts "closed loop retained: #{pre.witness.retained_loop}"
end

# Reopen one receipt and re-reduce it under the same device calibration.
reopened = dossier.reopen("dev-lin", "A1", "B1")
puts "reopened A1->B1:      #{reopened.octant} (#{reopened.bearing.round(2)} deg, #{reopened.device})"

# Apply the later place correction and replay again. The pre-correction
# report stays on file.
corrected = dossier.apply_correction(dossier.corrections.first)
post = corrected.audit!("post-correction")
puts "after correction?     #{post.feasible?} under #{post.solutions.first.device.id}"
puts "pre report retained?  #{!corrected.report("pre-correction").nil?}"
puts JSON.pretty_generate(post.to_h.slice(:solution_count, :frozen_legs))
