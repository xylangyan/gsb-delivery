require "test_helper"
require "stringio"
require "delegate"
require "shrine/storage/memory"
require "shrine/storage/versioned"
require "shrine/plugins/migration"

# Storage wrapper that records body-opening calls, so tests can assert that an
# inventory never reads stored content.
class TrackingStorage < SimpleDelegator
  attr_reader :open_calls

  def initialize(wrapped)
    super
    @open_calls = 0
  end

  def open(...)
    @open_calls += 1
    super
  end

  def open_generation(...)
    @open_calls += 1
    super
  end
end

describe Shrine::Plugins::Migration do
  before do
    @attacher = attacher do
      storages[:store] = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
      storages[:cold]  = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
      plugin :migration, cold: :cold
    end
    @shrine = @attacher.shrine_class
    @attacher_class = @shrine::Attacher
    @hot  = @shrine.find_storage(:store)
    @cold = @shrine.find_storage(:cold)
  end

  def upload(content, id = "document")
    @shrine.upload(fakeio(content), :store, location: id)
  end

  describe "Attacher.migrate" do
    it "copies the generation to the cold storage with identical bytes" do
      file = upload("shared body")

      migration = @attacher_class.migrate(file)

      assert_equal 1, migration.hot_generation
      assert_equal 1, migration.cold_generation
      assert_equal "shared body", @cold.open_generation("document", 1).read
      assert @hot.generation_exists?("document", 1)
      refute migration.committed?
    end

    it "fails without deleting the hot generation when bytes differ" do
      file = upload("original")
      corrupting_cold = SimpleDelegator.new(@cold)
      def corrupting_cold.upload(io, id, **options)
        super(StringIO.new("corrupted"), id, **options)
      end
      @shrine.storages[:cold] = corrupting_cold

      assert_raises(Shrine::Error) { @attacher_class.migrate(file) }

      assert_equal "original", @hot.open("document").read
      refute @cold.generation_exists?("document", 1)
    ensure
      @shrine.storages[:cold] = @cold
    end
  end

  describe "Attacher.commit_migration" do
    it "switches approved tickets and keeps unapproved ones on the hot storage" do
      file = upload("shared body")
      old_ticket = @attacher_class.issue_ticket(file)
      approved_ticket = @attacher_class.issue_ticket(file)
      @attacher_class.approve_ticket(approved_ticket)

      migration = @attacher_class.migrate(file)
      handover = @attacher_class.commit_migration(migration)

      assert migration.committed?
      assert_equal :store, @attacher_class.ticket_file(old_ticket).storage_key
      assert_equal :cold, @attacher_class.ticket_file(approved_ticket).storage_key
      assert_equal [1], handover.protected_generations
      assert_equal 1, handover.read_generation
      assert_equal [approved_ticket.ticket_id], handover.to_h[:switched_tickets]
    end
  end

  describe "Attacher.cleanup_migration" do
    it "retains the hot generation while a ticket still reads it" do
      file = upload("shared body")
      old_ticket = @attacher_class.issue_ticket(file)
      migration = @attacher_class.migrate(file)
      @attacher_class.commit_migration(migration)

      cleanup = @attacher_class.cleanup_migration(migration)

      assert cleanup.retained?
      assert_equal [1], cleanup.protected_generations
      assert_equal [], cleanup.read_generations
      assert @hot.generation_exists?("document", 1)
      assert @attacher_class.reclaim(file).retained?
    end

    it "deletes the hot generation once every hot reader closes" do
      file = upload("shared body")
      old_ticket = @attacher_class.issue_ticket(file)
      migration = @attacher_class.migrate(file)
      @attacher_class.commit_migration(migration)
      @attacher_class.cleanup_migration(migration)
      @attacher_class.close_ticket(old_ticket)

      cleanup = @attacher_class.cleanup_migration(migration)

      assert cleanup.completed?
      assert_equal [1], cleanup.deleted_generations
      refute @hot.generation_exists?("document", 1)
    end

    it "reopens the completed cleanup without running it again" do
      file = upload("shared body")
      migration = @attacher_class.migrate(file)
      @attacher_class.commit_migration(migration)
      cleanup = @attacher_class.cleanup_migration(migration)

      assert_same cleanup, @attacher_class.cleanup_migration(migration)
    end

    it "retains the hot generation when the cold generation is gone" do
      file = upload("shared body")
      migration = @attacher_class.migrate(file)
      handover = @attacher_class.commit_migration(migration)
      @cold.delete_generation("document", migration.cold_generation)

      cleanup = @attacher_class.cleanup_migration(migration)

      assert cleanup.retained?
      assert @hot.generation_exists?("document", 1)
      assert_same handover, @attacher_class.commit_migration(migration)
    end
  end

  describe "cold storage replacement" do
    it "protects the hot generation from an old cold receipt" do
      file = upload("shared body")
      approved_ticket = @attacher_class.issue_ticket(file)
      @attacher_class.approve_ticket(approved_ticket)
      migration = @attacher_class.migrate(file)
      @attacher_class.commit_migration(migration)

      @shrine.upload(fakeio("different body"), :cold, location: "document")

      assert_equal 2, @cold.current_generation("document")
      assert_equal "shared body", @attacher_class.ticket_file(approved_ticket).open { |io| io.read }
      assert @hot.generation_exists?("document", 1)
    end
  end

  describe "Attacher.migration_report" do
    it "lists migrations and tickets without reopening stored bodies" do
      file = upload("shared body")
      ticket = @attacher_class.issue_ticket(file)
      migration = @attacher_class.migrate(file)
      @attacher_class.commit_migration(migration)

      tracking_hot = TrackingStorage.new(@hot)
      @shrine.storages[:store] = tracking_hot

      entry = @attacher_class.migration_report.find { |item| item[:migration][:id] == "document" }

      assert_equal 0, tracking_hot.open_calls
      assert entry[:cold_generation_live]
      assert_equal [ticket.ticket_id], entry[:tickets].map { |data| data[:ticket_id] }
    end
  end
end
