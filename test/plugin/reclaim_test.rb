require "test_helper"
require "shrine/storage/memory"
require "shrine/storage/versioned"
require "shrine/plugins/reclaim"

describe Shrine::Plugins::Reclaim do
  before do
    @attacher = attacher do
      storages[:store] = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
      plugin :reclaim
    end
    @shrine   = @attacher.shrine_class
    @attacher_class = @shrine::Attacher
  end

  def upload(content, id = "document")
    @shrine.upload(fakeio(content), :store, location: id)
  end

  describe "UploadedFile" do
    it "#snapshot pins the current generation" do
      original = @shrine.upload(fakeio("one"), :store, location: "pinned")
      pinned = original.snapshot
      original.replace(fakeio("two"))

      assert_equal 1, pinned.pinned_generation
      assert pinned.snapshot?
      assert_equal "one", pinned.open { |io| io.read }
    end

    it "opens the pinned generation through a versioned storage" do
      original = upload("one")
      snapshot = original.snapshot
      original.replace(fakeio("two"))

      assert_equal "one", snapshot.open { |io| io.read }
      assert_equal "two", original.open { |io| io.read }
    end
  end

  describe "Attacher.claim_reference" do
    it "protects a generation while the claim is active" do
      original = upload("one")
      snapshot = original.snapshot
      claim = @attacher_class.claim_reference(snapshot, as: "preview")
      original.replace(fakeio("two"))

      references = @attacher_class.active_references(:store, "document", 1)

      assert_equal ["preview"], references.map(&:name)

      @attacher_class.release_reference(claim)

      assert_empty @attacher_class.active_references(:store, "document", 1)
    end
  end

  describe "Attacher.reclaim" do
    it "retains a generation that still has active references" do
      original = upload("one")
      snapshot = original.snapshot
      @attacher_class.claim_reference(snapshot, as: "preview")
      original.replace(fakeio("two"))

      order = @attacher_class.reclaim(snapshot)

      assert order.retained?
      assert_equal ["preview"], order.reference_names
      assert @shrine.find_storage(:store).generation_exists?("document", 1)
    end

    it "deletes the generation once references are released" do
      original = upload("one")
      snapshot = original.snapshot
      claim = @attacher_class.claim_reference(snapshot, as: "preview")
      original.replace(fakeio("two"))

      retained = @attacher_class.reclaim(snapshot)
      assert retained.retained?

      @attacher_class.release_reference(claim)
      completed = @attacher_class.reclaim(snapshot)

      assert completed.completed?
      assert_equal retained.order_id, completed.order_id
      refute @shrine.find_storage(:store).generation_exists?("document", 1)
      assert @shrine.find_storage(:store).generation_exists?("document", 2)
    end

    it "does not block reclamation on historical index entries" do
      original = upload("one")
      snapshot = original.snapshot
      original.replace(fakeio("two"))

      order = @attacher_class.reclaim(snapshot)

      assert order.completed?
    end

    it "never deletes a newer generation occupying the location on retry" do
      original = upload("one")
      snapshot = original.snapshot
      order = @attacher_class.reclaim(snapshot)
      original.replace(fakeio("two"))
      original.replace(fakeio("three"))

      retry_order = @attacher_class.reclaim(snapshot)

      assert_equal order.order_id, retry_order.order_id
      assert retry_order.completed?
      storage = @shrine.find_storage(:store)
      assert storage.generation_exists?("document", 3)
      refute storage.generation_exists?("document", 1)
    end

    it "deletes only the referenced generation when the location moved on" do
      original = upload("one", "moving")
      old = @shrine::UploadedFile.new(id: "moving", storage: :store, metadata: { "generation" => 1 })
      original.replace(fakeio("two"))

      order = @attacher_class.reclaim(old)

      assert order.completed?
      storage = @shrine.find_storage(:store)
      refute storage.generation_exists?("moving", 1)
      assert_equal "two", storage.open("moving").read
    end

    it "keeps a formally re-borrowed generation" do
      original = upload("one", "borrowed")
      original.replace(fakeio("two"))
      storage = @shrine.find_storage(:store)
      storage.restore_generation("borrowed", 1)
      borrowed = @shrine::UploadedFile.new(id: "borrowed", storage: :store, metadata: { "generation" => 1 })
      claim = @attacher_class.claim_reference(borrowed, as: "re-borrow")

      order = @attacher_class.reclaim(borrowed)

      assert order.retained?
      assert storage.generation_exists?("borrowed", 1)

      @attacher_class.release_reference(claim)
    end
  end

  describe "Attacher.reclaim_status" do
    it "returns unknown, retained and completed per generation" do
      original = upload("one")
      snapshot = original.snapshot
      claim = @attacher_class.claim_reference(snapshot, as: "preview")
      original.replace(fakeio("two"))

      assert_equal :unknown, @attacher_class.reclaim_status(:store, "document", 2)

      @attacher_class.reclaim(snapshot)
      assert_equal :retained, @attacher_class.reclaim_status(:store, "document", 1)

      @attacher_class.release_reference(claim)
      @attacher_class.reclaim(snapshot)
      assert_equal :completed, @attacher_class.reclaim_status(:store, "document", 1)
    end
  end

  describe "Attacher.reclaim_lookup" do
    it "reports whether active references currently exist" do
      original = upload("one")
      snapshot = original.snapshot
      claim = @attacher_class.claim_reference(snapshot, as: "preview")

      lookup = @attacher_class.reclaim_lookup(:store, "document", 1)

      assert lookup.unknown?
      assert lookup.referenced?

      @attacher_class.release_reference(claim)

      refute @attacher_class.reclaim_lookup(:store, "document", 1).referenced?
    end
  end

  describe "Attacher.reclaim_reference" do
    it "picks up dynamically reported references" do
      original = upload("one")
      snapshot = original.snapshot
      original.replace(fakeio("two"))
      @attacher_class.reclaim_reference(:exports) { [snapshot] }

      order = @attacher_class.reclaim(snapshot)

      assert order.retained?
      assert_equal [:exports], order.reference_names
    end
  end
end
