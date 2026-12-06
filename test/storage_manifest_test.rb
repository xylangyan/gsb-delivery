require "test_helper"
require "shrine/storage_manifest"

describe Shrine::StorageManifest do
  def sample_a(permits: nil, verified: true)
    permits ||= [      { id: 1, from: :archive_a, to: :C, from_generation: "v7", to_generation: "v7", cost: 2, relay: true },
      { id: 2, from: :C, to: :B, from_generation: "v7", to_generation: "v7", cost: 1 },
      { id: 3, from: :C, to: :D, from_generation: "v7", to_generation: "v7", cost: 1 },
      { id: 4, from: :cold_a, to: :B, from_generation: "v7", to_generation: "v7", cost: 3 },
      { id: 5, from: :cold_a, to: :D, from_generation: "v7", to_generation: "v7", cost: 4 },
    ]

    Shrine::StorageManifest.new(
      target: { id: "attachment-1", generation: "v7", digest: "sha256:abc" },
      targets: [:B, :D],
      registrations: {
        archive_a: :A,
        cold_a:    :A,
        C:         :C,
        B:         :B,
        D:         :D,
      },
      receipts: [
        { warehouse: :A, generation: "v7", verified: verified },
        { warehouse: :B, generation: "v6", verified: true },
      ],
      permits: permits,
    )
  end

  def sample_a_without_relay
    permits = [
      { id: 1, from: :archive_a, to: :C, from_generation: "v7", to_generation: "v7", cost: 2 },
      { id: 2, from: :C, to: :B, from_generation: "v7", to_generation: "v7", cost: 1 },
      { id: 3, from: :C, to: :D, from_generation: "v7", to_generation: "v7", cost: 1 },
      { id: 4, from: :cold_a, to: :B, from_generation: "v7", to_generation: "v7", cost: 3 },
      { id: 5, from: :cold_a, to: :D, from_generation: "v7", to_generation: "v7", cost: 4 },
    ]
    sample_a(permits: permits)
  end

  describe "loading a local manifest" do
    it "builds from a JSON manifest file" do
      json = {
        target: { id: "attachment-1", generation: "v7", digest: "d", targets: ["B"] },
        registrations: { a: "A", b: "B" },
        receipts: [{ warehouse: "A", generation: "v7" }],
        permits: [{ id: 1, from: "a", to: "b", from_generation: "v7", to_generation: "v7", cost: 1 }],
      }.to_json

      path = File.join(Dir.tmpdir, "manifest-#{rand(1_000_000)}.json")
      File.write(path, json)
      manifest = Shrine::StorageManifest.from_file(path)
      assert_equal 1, manifest.plan.minimum_cost

      manifest = Shrine::StorageManifest.from_json(json)
      assert_equal 1, manifest.plan.minimum_cost

      assert_equal 1, manifest.replay(content: "bytes").uploads.length
    ensure
      File.unlink(path) if path && File.exist?(path)
    end
  end

  describe "sample A" do
    it "uses the shared relay and charges only for each actual transfer" do
      plan = sample_a.plan

      assert plan.feasible?
      assert_equal 4, plan.minimum_cost
      assert_equal [1, 2, 3], plan.permit_ids

      first, to_b, to_d = plan.hops
      assert_equal :archive_a, first.from
      assert_equal :C, first.to
      assert_equal "existing", first.basis_kind
      assert_equal "A", first.basis.warehouse

      assert_equal :C, to_b.from
      assert_equal :B, to_b.to
      assert_equal "new", to_b.basis_kind
      assert_equal 1, to_b.basis_hop_index

      assert_equal :C, to_d.from
      assert_equal :D, to_d.to
      assert_equal 1, to_d.basis_hop_index
      assert_equal [1, 2, 3], plan.hops.map(&:permit_id)
    end

    it "replays only the selected transfers and reopens both targets" do
      manifest = sample_a
      replay = manifest.replay(content: "version seven bytes")

      assert replay.success?, replay.errors.inspect

      assert_equal ["C", "B", "D"], replay.uploads.map { |upload| upload["storage"] }
      assert_equal [1, 2, 3], replay.uploads.map { |upload| upload["permit_id"] }
      assert_empty replay.unexpected_uploads
      assert_equal ["attachment-1/v7"], replay.storages[:C].transfer_log
      assert_equal ["attachment-1/v7"], replay.storages[:B].transfer_log
      assert_equal ["attachment-1/v7"], replay.storages[:D].transfer_log
      assert_empty replay.storages[:archive_a].transfer_log
      assert_empty replay.storages[:cold_a].transfer_log

      assert replay.reopened.key?("B")
      assert replay.reopened.key?("D")
      assert_equal "v7", replay.reopened["B"]["generation"]

      assert_equal "version seven bytes", replay.storages[:B].open(replay.reopened["B"]["location"]).read
      assert_equal "version seven bytes", replay.storages[:D].open(replay.reopened["D"]["location"]).read

      assert replay.storages[:B].store.key?("attachment-1/v6")
    end

    it "falls back to direct cold_a transfers when C may not relay" do
      manifest = sample_a_without_relay
      plan = manifest.plan

      assert plan.feasible?
      assert_equal 7, plan.minimum_cost
      assert_equal [4, 5], plan.permit_ids

      replay = manifest.replay(content: "version seven bytes")
      assert replay.success?, replay.errors.inspect
      assert_equal ["B", "D"], replay.uploads.map { |upload| upload["storage"] }
      assert_equal [4, 5], replay.uploads.map { |upload| upload["permit_id"] }
    end

    it "reports an impossible recovery when the v7 receipt is withdrawn" do
      manifest = sample_a(verified: false)
      plan = manifest.plan

      refute plan.feasible?
      assert_equal ["B", "D"], plan.uncovered
      assert_nil plan.minimum_cost
      assert plan.reasons.any? { |reason| reason.include?("no verified receipt") }
      assert plan.reasons.any? { |reason| reason.include?("generation v6") }

      replay = manifest.replay(content: "version seven bytes")
      refute replay.success?
      refute replay.recovered?
      assert replay.errors.any? { |error| error.include?("cannot restore") }
      assert_empty replay.reopened
    end
  end

  describe "planning rules" do
    it "does not treat a matching-digest old generation as the target generation" do
      manifest = sample_a(verified: false)
      plan = manifest.plan

      refute plan.feasible?
      refute plan.hops.any? { |hop| hop.source_receipt.generation == "v6" }
    end

    it "only allows sending onward after a relay-capable success" do
      manifest = sample_a_without_relay
      plan = manifest.plan

      refute plan.permit_ids.include?(2)
      refute plan.permit_ids.include?(3)
      assert_equal [4, 5], plan.permit_ids
    end

    it "counts a shared relay only once" do
      plan = sample_a.plan

      assert_equal 3, plan.hops.length
      assert_equal [1, 2, 3], plan.permit_ids
      assert_equal 4, plan.hops.sum(&:cost)
    end

    it "selects the lexicographically smallest permit sequence among equal-cost plans" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:C],
        registrations: { a: :A, c1: :C, c2: :C },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 7, from: :a, to: :c1, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 2, from: :a, to: :c2, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal [2], plan.permit_ids
    end

    it "compares equal-cost routes by their full permit id sequence" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, c: :C, b: :B },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 5, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 6, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 2 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal 2, plan.minimum_cost
      assert_equal [1], plan.permit_ids

      relay_first = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, c: :C, b: :B },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 2, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 3, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 2 },
        ],
      )

      assert_equal [1, 2], relay_first.plan.permit_ids
    end

    it "does not use the same permit twice" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, b: :B },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal [1], plan.permit_ids
    end

    it "needs both permits when the relay permit cannot be reused" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B, :D],
        registrations: { a: :A, c: :C, b: :B, d: :D },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 2, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 3, from: :c, to: :d, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal 3, plan.minimum_cost
      assert_equal [1, 2, 3], plan.permit_ids
    end

    it "needs every intermediate transfer to authorize relaying" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:D],
        registrations: { a: :A, c: :C, b: :B, d: :D },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 2, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 3, from: :b, to: :d, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 4, from: :c, to: :d, from_generation: "v7", to_generation: "v7", cost: 3 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal [1, 4], plan.permit_ids
      assert_equal 4, plan.minimum_cost
    end

    it "chains relays when each receiving transfer is relay-authorized" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:D],
        registrations: { a: :A, c: :C, b: :B, d: :D },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 2, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 3, from: :b, to: :d, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 4, from: :c, to: :d, from_generation: "v7", to_generation: "v7", cost: 3 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal [1, 2, 3], plan.permit_ids
      assert_equal 3, plan.minimum_cost
    end

    it "reports a missing permit by target warehouse" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B, :D],
        registrations: { a: :A, b: :B, d: :D },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      refute plan.feasible?
      assert_equal ["D"], plan.uncovered
      assert plan.reasons.any? { |reason|
        reason.include?("warehouse D") && reason.include?("no permit writes")
      }
    end

    it "does not treat an untrusted target-generation receipt as a source" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, b: :B },
        receipts: [{ warehouse: :A, generation: "v7", verified: false }],
        permits: [
          { id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      refute plan.feasible?
      assert_equal ["B"], plan.uncovered
      assert plan.reasons.any? { |reason| reason.include?("unsigned") }
      refute plan.hops.any?
    end

    it "uses an already-covered warehouse as a source without re-copying it" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B, :D],
        registrations: { a: :A, c: :C, b: :B, d: :D },
        receipts: [
          { warehouse: :A, generation: "v7" },
          { warehouse: :B, generation: "v7" },
        ],
        permits: [
          { id: 1, from: :a, to: :c, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 2, from: :c, to: :b, from_generation: "v7", to_generation: "v7", cost: 1, relay: true },
          { id: 3, from: :b, to: :d, from_generation: "v7", to_generation: "v7", cost: 1 },
          { id: 4, from: :a, to: :d, from_generation: "v7", to_generation: "v7", cost: 5 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal 1, plan.minimum_cost
      assert_equal [3], plan.permit_ids
    end

    it "requires content for replay" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, b: :B },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [{ id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 }],
      )

      error = assert_raises(Shrine::StorageManifest::Error) { manifest.replay }
      assert_match(/content/, error.message)
    end

    it "makes no hops when every target warehouse already has a verified receipt" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a: :A, b: :B },
        receipts: [
          { warehouse: :A, generation: "v7" },
          { warehouse: :B, generation: "v7" },
        ],
        permits: [
          { id: 1, from: :a, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal 0, plan.minimum_cost
      assert_empty plan.hops

      replay = manifest.replay(content: "bytes")
      assert replay.success?, replay.errors.inspect
      assert_empty replay.uploads
      assert_equal "b", replay.target_locations["B"]["storage"]
      assert replay.readable_receipts.all? { |receipt| receipt["readable"] }
    end
  end

  describe "storage registrations" do
    it "shares receipts by physical warehouse while permits still choose the door" do
      manifest = sample_a
      plan = manifest.plan

      assert_equal :A.to_s, plan.hops.first.basis.warehouse
      assert_equal "archive_a", plan.hops.first.basis.storage.to_s

      replay = manifest.replay(content: "bytes")
      assert replay.success?, replay.errors.inspect
      assert_equal [], replay.unexpected_uploads
    end

    it "can enter the same warehouse through a different door on a later hop" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:B],
        registrations: { a_front: :A, a_back: :A, b: :B },
        receipts: [{ warehouse: :A, generation: "v7" }],
        permits: [
          { id: 1, from: :a_back, to: :b, from_generation: "v7", to_generation: "v7", cost: 1 },
        ],
      )

      plan = manifest.plan
      assert plan.feasible?
      assert_equal :a_back, plan.hops.first.from
      assert_equal 1, plan.minimum_cost

      replay = manifest.replay(content: "bytes")
      assert replay.success?, replay.errors.inspect
      assert_equal "bytes", replay.storages[:a_back].open(plan.hops.first.basis.location).read
    end

    it "does not allow a permit to copy into its own physical warehouse" do
      manifest = Shrine::StorageManifest.new(
        target: { id: "attachment-1", generation: "v7", digest: "d" },
        targets: [:A],
        registrations: { a_front: :A, a_back: :A },
        receipts: [{ warehouse: :A, generation: "v6", verified: false }],
        permits: [
          { id: 1, from: :a_front, to: :a_back, from_generation: "v7", to_generation: "v7", cost: 0, relay: true },
        ],
      )

      plan = manifest.plan
      refute plan.feasible?
      assert_equal ["A"], plan.uncovered
    end
  end
end
