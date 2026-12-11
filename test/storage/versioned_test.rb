require "test_helper"
require "shrine/storage/memory"
require "shrine/storage/versioned"
require "shrine/storage/linter"

describe Shrine::Storage::Versioned do
  before do
    @versioned = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
  end

  it "passes the linter" do
    assert Shrine::Storage::Linter.call(@versioned)
  end

  describe "#upload" do
    it "creates a new generation for each upload to the same location" do
      @versioned.upload(fakeio("one"), "document")
      @versioned.upload(fakeio("two"), "document")

      assert_equal 2, @versioned.current_generation("document")
      assert_equal [1, 2], @versioned.generations("document")
      assert_equal "two", @versioned.open("document").read
      assert_equal "one", @versioned.open_generation("document", 1).read
    end

    it "never reuses generation numbers" do
      @versioned.upload(fakeio("one"), "document")
      @versioned.upload(fakeio("two"), "document")
      @versioned.delete_generation("document", 2)
      @versioned.upload(fakeio("three"), "document")

      assert_equal 3, @versioned.current_generation("document")
      assert_equal [1, 3], @versioned.generations("document")
    end
  end

  describe "#open" do
    it "raises FileNotFound when the location has no current generation" do
      assert_raises(Shrine::FileNotFound) { @versioned.open("missing") }
    end

    it "does not create an index entry for a missing location" do
      @versioned.current_generation("missing") rescue nil
      @versioned.exists?("missing")

      refute_includes @versioned.ids, "missing"
    end
  end

  describe "#exists?" do
    it "follows the current generation" do
      @versioned.upload(fakeio("one"), "document")

      assert @versioned.exists?("document")

      @versioned.delete("document")

      refute @versioned.exists?("document")
    end
  end

  describe "#delete" do
    it "deletes only the current generation and clears the pointer" do
      @versioned.upload(fakeio("one"), "document")
      @versioned.upload(fakeio("two"), "document")

      @versioned.delete("document")

      refute @versioned.generation_exists?("document", 2)
      assert @versioned.generation_exists?("document", 1)
      assert_nil @versioned.current_generation("document")
    end

    it "is a no-op when the location is unknown" do
      assert_nil @versioned.delete("missing")
    end
  end

  describe "#delete_generation" do
    it "returns whether a generation blob existed" do
      @versioned.upload(fakeio("one"), "document")

      assert @versioned.delete_generation("document", 1)
      refute @versioned.delete_generation("document", 1)
    end
  end

  describe "#restore_generation" do
    it "points the location back to an existing generation" do
      @versioned.upload(fakeio("one"), "document")
      @versioned.upload(fakeio("two"), "document")

      @versioned.restore_generation("document", 1)

      assert_equal 1, @versioned.current_generation("document")
      assert_equal "one", @versioned.open("document").read
    end

    it "fails when the generation doesn't exist" do
      @versioned.upload(fakeio("one"), "document")

      assert_raises(Shrine::Error) { @versioned.restore_generation("document", 2) }
    end
  end

  describe "#delete_prefixed" do
    it "removes matching locations and keeps the rest" do
      @versioned.upload(fakeio("a"), "a/a")
      @versioned.upload(fakeio("b"), "a/b")
      @versioned.upload(fakeio("c"), "b/a")

      @versioned.delete_prefixed("a/")

      refute @versioned.exists?("a/a")
      refute @versioned.exists?("a/b")
      assert @versioned.exists?("b/a")
    end
  end

  describe "#clear!" do
    it "removes every generation and index entry" do
      @versioned.upload(fakeio("one"), "document")
      @versioned.upload(fakeio("two"), "document")

      @versioned.clear!

      assert_equal [], @versioned.ids
      refute @versioned.exists?("document")
    end
  end
end
