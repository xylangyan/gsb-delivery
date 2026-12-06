# frozen_string_literal: true

require "mime/types"
require "minitest_helper"

describe MIME::Types::Revision do
  def type(content_type, extensions, preferred = nil)
    MIME::Type.new(
      "content-type" => content_type,
      "extensions" => extensions,
      "preferred-extension" => preferred
    )
  end

  def catalog(*types)
    MIME::Types.new.tap { |registry| registry.add(*types, :silent) }
  end

  describe "extension re-registration" do
    it "withdraws extensions removed through Type#extensions=" do
      plain = type("text/plain", %w[txt asc])
      registry = catalog(plain)

      assert_includes registry.type_for("x.txt").map(&:content_type), "text/plain"

      plain.extensions = %w[text]

      assert_empty registry.type_for("x.txt")
      assert_empty registry.type_for("x.asc")
      assert_equal %w[text/plain], registry.type_for("x.text").map(&:content_type)
    end

    it "updates every catalog sharing the corrected definition" do
      shared = type("application/x-lab", %w[old raw], "old")
      first = catalog(shared)
      second = catalog(shared)

      shared.extensions = %w[raw new]

      [first, second].each do |registry|
        assert_empty registry.type_for("x.old")
        assert_equal %w[application/x-lab], registry.type_for("x.new").map(&:content_type)
        assert_equal %w[application/x-lab], registry.type_for("x.raw").map(&:content_type)
      end
    end

    it "leaves an independent same-name registration in another catalog alone" do
      shared = type("application/x-lab", %w[old raw], "old")
      independent = type("application/x-lab", %w[labc], "labc")
      first = catalog(shared)
      other = catalog(independent)

      shared.extensions = %w[raw new]

      assert_empty first.type_for("x.old")
      assert_equal %w[application/x-lab], other.type_for("x.labc").map(&:content_type)
      assert_empty other.type_for("x.new")
    end
  end

  describe "construction validation" do
    it "accepts lowercase ASCII letters and digits" do
      revision = MIME::Types::Revision.new(
        type: type("application/x-lab", %w[old]), add: %w[new1 a2]
      )

      assert_equal 1, revision.changes.size
    end

    it "rejects empty, uppercase, punctuation and non-ASCII extensions" do
      base = type("application/x-lab", %w[old])

      ["", "UPPER", "with-dash", "under_score", "dot.txt", "sp ace", "éxt"].each do |bad|
        error = assert_raises(MIME::Types::Revision::InvalidChange) do
          MIME::Types::Revision.new(type: base, add: bad)
        end

        assert_match(/invalid extension/, error.message)
      end
    end

    it "validates the preferred extension as well" do
      base = type("application/x-lab", %w[old])

      assert_raises(MIME::Types::Revision::InvalidChange) do
        MIME::Types::Revision.new(type: base, preferred_extension: "OLD")
      end
    end

    it "rejects an empty revision and a change without a type" do
      assert_raises(MIME::Types::Revision::InvalidChange) do
        MIME::Types::Revision.new([])
      end

      assert_raises(MIME::Types::Revision::InvalidChange) do
        MIME::Types::Revision.new(add: "new")
      end
    end

    it "rejects removing and adding the same extension in one change" do
      base = type("application/x-lab", %w[old])

      assert_raises(MIME::Types::Revision::InvalidChange) do
        MIME::Types::Revision.new(type: base, remove: "old", add: "old")
      end
    end

    it "still permits arbitrary extensions through the ordinary Type#extensions= entry point" do
      plain = type("text/plain", %w[txt])

      plain.extensions = %w[UPPER with-dash .htaccess]
      plain.preferred_extension = "UPPER"

      assert_equal %w[UPPER with-dash .htaccess], plain.extensions
      assert_equal "UPPER", plain.preferred_extension
    end
  end

  describe "atomic application" do
    let(:shared) { type("application/x-lab", %w[old raw], "old") }
    let(:independent) { type("application/x-lab", %w[labc], "labc") }
    let(:legacy) { type("application/x-legacy", %w[old], "old") }
    let(:first) { catalog(shared, legacy) }
    let(:second) { catalog(shared) }
    let(:other) { catalog(independent) }

    before do
      first
      second
      other
    end

    let(:revision) do
      MIME::Types::Revision.new([
        {type: shared, remove: "old", add: "new", preferred_extension: "new"},
        {type: independent, add: "old", preferred_extension: "old"}
      ])
    end

    it "moves an extension between definitions and swaps preferred extensions" do
      first.apply_revision(revision)

      assert_equal %w[raw new], shared.extensions
      assert_equal "new", shared.preferred_extension
      assert_equal %w[labc old], independent.extensions
      assert_equal "old", independent.preferred_extension
    end

    it "reindexes all catalogs holding the shared definition but not the independent one" do
      first.apply_revision(revision)

      assert_equal %w[application/x-legacy], first.type_for("x.old").map(&:content_type)
      assert_empty second.type_for("x.old")
      [first, second].each do |registry|
        assert_equal %w[application/x-lab], registry.type_for("x.new").map(&:content_type)
        assert_equal %w[application/x-lab], registry.type_for("x.raw").map(&:content_type)
      end

      assert_equal %w[application/x-lab], other.type_for("x.old").map(&:content_type)
      assert_empty other.type_for("x.new")
    end

    it "bumps the revision version only on catalogs holding a changed definition" do
      first.apply_revision(revision)

      assert_equal 1, first.revision_version
      assert_equal 1, second.revision_version
      assert_equal 1, other.revision_version

      untouched = catalog(type("application/x-untouched", %w[u]))
      assert_equal 0, untouched.revision_version
    end

    it "rejects a withdrawn extension without leaving a half-applied change group" do
      first.apply_revision(revision)

      snapshot = [shared.extensions.dup, independent.extensions.dup, first.revision_version]

      assert_raises(MIME::Types::Revision::InvalidChange) do
        first.apply_revision(MIME::Types::Revision.new(type: shared, remove: "old"))
      end

      assert_equal snapshot[0], shared.extensions
      assert_equal snapshot[1], independent.extensions
      assert_equal snapshot[2], first.revision_version
      assert_equal %w[application/x-legacy], first.type_for("x.old").map(&:content_type)
    end

    it "rejects a definition unknown to every target catalog atomically" do
      stranger = type("application/x-stranger", %w[strange])

      assert_raises(MIME::Types::Revision::InvalidChange) do
        first.apply_revision(MIME::Types::Revision.new(type: stranger, add: "seen"))
      end

      assert_equal 0, first.revision_version
      assert_empty first.type_for("x.seen")
    end
  end
end

describe MIME::Types::Query do
  def type(content_type, extensions, preferred = nil)
    MIME::Type.new(
      "content-type" => content_type,
      "extensions" => extensions,
      "preferred-extension" => preferred
    )
  end

  def catalog(*types)
    MIME::Types.new.tap { |registry| registry.add(*types, :silent) }
  end

  let(:shared) { type("application/x-lab", %w[old raw], "old") }
  let(:independent) { type("application/x-lab", %w[labc], "labc") }
  let(:legacy) { type("application/x-legacy", %w[old], "old") }
  let(:first) { catalog(shared, legacy) }
  let(:second) { catalog(shared) }
  let(:other) { catalog(independent) }

  before do
    first
    second
    other
  end

  let(:revision) do
    MIME::Types::Revision.new([
      {type: shared, remove: "old", add: "new", preferred_extension: "new"},
      {type: independent, add: "old", preferred_extension: "old"}
    ])
  end

  it "pins a whole verification session to the catalog revision at open time" do
    query = first.query

    assert_equal 0, query.version
    assert_equal %w[application/x-lab application/x-legacy],
      query.type_for("sample.old").map(&:content_type)

    first.apply_revision(revision)

    group = query.type_for(%w[sample.raw sample.old]).map(&:content_type)

    assert_equal %w[application/x-lab application/x-legacy], group
    assert_equal 1, first.revision_version
  end

  it "keeps the extensions and preferred extension that participated in the original ordering" do
    query = first.query
    first.apply_revision(revision)

    receipt = query.type_for("sample.raw").first

    assert_equal 0, receipt.version
    assert_equal %w[old raw], receipt.extensions
    assert_equal "old", receipt.preferred_extension
    assert_equal "application/x-lab", receipt.content_type
    assert_same shared, receipt.type
    assert_same first, receipt.catalog
  end

  it "resolves newly opened queries against the corrected clean catalog" do
    first.apply_revision(revision)

    new_first = first.query
    new_second = second.query

    assert_equal 1, new_first.version
    assert_equal 1, new_second.version
    assert_equal %w[application/x-legacy], new_first.type_for("x.old").map(&:content_type)
    assert_empty new_second.type_for("x.old")
    [new_first, new_second].each do |query|
      assert_equal %w[application/x-lab], query.type_for("x.new").map(&:content_type)
      assert_equal %w[application/x-lab], query.type_for("x.raw").map(&:content_type)
    end
  end

  it "orders whole groups by the native priority rules using snapshot state" do
    pristine_shared = type("application/x-lab", %w[old raw], "old")
    pristine_legacy = type("application/x-legacy", %w[old], "old")
    pristine = catalog(pristine_shared, pristine_legacy)

    query = first.query
    first.apply_revision(revision)

    wanted = %w[sample.raw sample.old]
    receipts = query.type_for(wanted)

    assert_equal pristine.type_for(wanted).map(&:content_type),
      receipts.map(&:content_type)
    assert_equal %w[application/x-lab application/x-legacy],
      receipts.map(&:content_type)
  end

  it "resolves an independent same-name registration through its own definition" do
    first.apply_revision(revision)
    query = other.query

    receipt = query.type_for("x.old").first

    assert_equal "application/x-lab", receipt.content_type
    assert_same independent, receipt.type
    assert_same other, receipt.catalog
    assert_equal %w[labc old], receipt.extensions
    assert_equal "old", receipt.preferred_extension
  end

  it "explains why equal display names come from separate registrations" do
    first.apply_revision(revision)

    first_receipt = first.query.type_for("x.new").first
    other_receipt = other.query.type_for("x.old").first

    assert first_receipt.same_display_name?(other_receipt)
    assert first_receipt.distinct_from?(other_receipt)

    explanation = first_receipt.explain_distinction(other_receipt)

    assert_match(/separate registrations/, explanation)
    assert_match(/different MIME::Type definition objects/, explanation)
    assert_match(/different catalogs/, explanation)
    assert_nil first_receipt.explain_distinction(first_receipt)
    assert_match(/MIME::Type definition/, other_receipt.registration_note)
    assert_match(/catalog/, other_receipt.registration_note)
  end

  it "requires a MIME::Types catalog" do
    assert_raises(ArgumentError) { MIME::Types::Query.new(Object.new) }
  end
end
