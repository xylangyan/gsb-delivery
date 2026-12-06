require "shrine/storage_manifest"

PERMITS = [
  { id: 1, from: :archive_a, to: :C, from_generation: "v7", to_generation: "v7", cost: 2, relay: true },
  { id: 2, from: :C, to: :B, from_generation: "v7", to_generation: "v7", cost: 1 },
  { id: 3, from: :C, to: :D, from_generation: "v7", to_generation: "v7", cost: 1 },
  { id: 4, from: :cold_a, to: :B, from_generation: "v7", to_generation: "v7", cost: 3 },
  { id: 5, from: :cold_a, to: :D, from_generation: "v7", to_generation: "v7", cost: 4 },
]

def manifest(permits:, verified: true)
  Shrine::StorageManifest.new(
    target: { id: "attachment-1", generation: "v7", digest: "sha256:abc" },
    targets: [:B, :D],
    registrations: { archive_a: :A, cold_a: :A, C: :C, B: :B, D: :D },
    receipts: [
      { warehouse: :A, generation: "v7", verified: verified },
      { warehouse: :B, generation: "v6", verified: true },
    ],
    permits: permits,
  )
end

def report(label, manifest)
  plan = manifest.plan
  puts "=== #{label} ==="
  if plan.feasible?
    puts "cost: #{plan.minimum_cost}"
    puts "permits: #{plan.permit_ids.inspect}"
    plan.hops.each do |hop|
      puts "hop #{hop.index}: #{hop.from} -> #{hop.to} cost #{hop.cost}; " \
        "basis: #{hop.basis_description}; new receipt: " \
        "#{hop.receipt.warehouse}/#{hop.receipt.generation}"
    end
    replay = manifest.replay(content: "version seven bytes")
    puts "replay: #{replay.success? ? 'ok' : replay.errors.inspect}"
    replay.reopened.each do |warehouse, info|
      puts "reopened #{warehouse}: #{info['storage']}/#{info['location']} " \
        "(#{info['generation']}, #{info['digest']})"
    end
  else
    puts "not recoverable: #{plan.uncovered.inspect}"
    plan.reasons.each { |reason| puts "- #{reason}" }
  end
  puts
end

report("relay through C", manifest(permits: PERMITS))
report("C relay withdrawn", manifest(permits: PERMITS.map { |permit|
  permit[:id] == 1 ? permit.merge(relay: false) : permit
}))
report("archive_a v7 receipt withdrawn", manifest(permits: PERMITS, verified: false))
