require "geocoder/survey"

namespace :survey do
  desc "Replay a coastal survey dossier JSON and print the inventory report"
  task :audit, [:path] do |_task, args|
    path = args[:path] or raise "usage: rake survey:audit[path/to/dossier.json]"
    dossier = Geocoder::Survey::Dossier.load_file(path)
    report = dossier.audit!("native")
    puts JSON.pretty_generate(report.to_h)
  end

  desc "Replay a dossier, apply every correction, and print before/after reports"
  task :replay, [:path] do |_task, args|
    path = args[:path] or raise "usage: rake survey:replay[path/to/dossier.json]"
    dossier = Geocoder::Survey::Dossier.load_file(path)
    current = dossier
    current.audit!("pre-correction")
    dossier.corrections.each do |correction|
      current = current.apply_correction(correction)
      current.audit!("post-correction-#{correction.id}")
    end
    puts JSON.pretty_generate(current.to_h)
  end
end
