# frozen_string_literal: true

require "mime/types"
require "minitest_helper"
require "tmpdir"

describe MIME::Types::Book do
  def books_dir
    File.expand_path("../fixture/books", __FILE__)
  end

  def west_path
    File.join(books_dir, "counter-west.json")
  end

  def east_path
    File.join(books_dir, "counter-east.json")
  end

  def ledger_path
    File.join(books_dir, "ledger-new.json")
  end

  def receipt_path(name)
    File.join(books_dir, "receipts", name)
  end

  def west_book(id: "west")
    MIME::Types::Book.load(west_path, id: id)
  end

  def east_book(id: "east")
    MIME::Types::Book.load(east_path, id: id)
  end

  def merged_archive(order: %w[west east])
    books =
      order.map { |name|
        case name
        when "west" then west_book
        when "east" then east_book
        else raise ArgumentError, name
        end
      }
    MIME::Types::Archive.new(id: "test-archive", books: books)
  end

  it "loads ordered occurrences with original 1-based numbers and read accounting" do
    book = west_book

    assert_equal "west", book.id
    assert_equal 3, book.entries.size
    assert_equal [1, 2, 3], book.entries.map(&:number)
    assert_equal "application/x-gsb-shared", book.entries.first.content_type
    assert_equal "application/x-gsb-west", book.entries.last.content_type

    assert_equal File.expand_path(west_path), book.source
    assert_equal "json", book.format
    assert_equal File.size(west_path), book.io["bytes"]
    assert_equal 1, book.io["reads"]
    assert_equal 3, book.io["records"]
    assert book.fingerprint.is_a?(String)
  end

  it "keeps each book's own lookup state separate" do
    west = west_book
    east = east_book

    west_bundle = west.type_for("bpk").first
    east_bundle = east.type_for("bpk").first

    assert west_bundle.registered?
    assert_equal %w[bpk], west_bundle.extensions
    assert_equal "bpk", west_bundle.preferred_extension

    refute east_bundle.registered?
    assert_equal %w[bpk bp2], east_bundle.extensions
    assert_equal "bp2", east_bundle.preferred_extension

    assert_equal ["application/x-gsb-west"], west.type_for("westcat").map(&:to_s)
    assert_empty east.type_for("westcat")
    assert_equal ["application/x-gsb-east"], east.type_for("eastcat").map(&:to_s)
    assert_empty west.type_for("eastcat")
  end

  it "gives identical fingerprints to identical shared records from different counters" do
    shared_west = west_book.entries.first
    shared_east = east_book.entries.first

    assert_equal "application/x-gsb-shared", shared_west.content_type
    assert_equal shared_west.fingerprint, shared_east.fingerprint
    refute_equal west_book.entries[1].fingerprint, east_book.entries[1].fingerprint
  end

  it "round-trips a complete catalog through a reopenable JSON file" do
    Dir.mktmpdir do |tmp|
      catalog = File.join(tmp, "book.json")
      west_book.write_catalog(catalog)

      reopened = MIME::Types::Book.load(catalog, id: "reopened")
      assert_equal 3, reopened.entries.size
      assert_equal [1, 2, 3], reopened.entries.map(&:number)
      assert_equal %w[bpk], reopened.type_for("bpk").first.extensions
      assert reopened.type_for("westcat").first.registered? == false
    end
  end

  it "builds a book from in-memory records without reading a file" do
    book = MIME::Types::Book.from_records(
      [{ "content-type" => "application/x-memory", "extensions" => %w[mem] }],
      id: "memory-book"
    )

    assert_equal "memory-book", book.id
    assert_equal 0, book.io["reads"]
    assert_equal 1, book.entries.size
    assert_equal ["application/x-memory"], book.type_for("mem").map(&:to_s)
  end

  it "rejects an unsupported book format" do
    Dir.mktmpdir do |tmp|
      weird = File.join(tmp, "book.odd")
      File.write(weird, "[]")
      assert_raises(ArgumentError) { MIME::Types::Book.load(weird) }
    end
  end
end

describe MIME::Types::Archive do
  def books_dir
    File.expand_path("../fixture/books", __FILE__)
  end

  def west_path
    File.join(books_dir, "counter-west.json")
  end

  def east_path
    File.join(books_dir, "counter-east.json")
  end

  def ledger_path
    File.join(books_dir, "ledger-new.json")
  end

  def receipt_path(name)
    File.join(books_dir, "receipts", name)
  end

  def west_book(id: "west")
    MIME::Types::Book.load(west_path, id: id)
  end

  def east_book(id: "east")
    MIME::Types::Book.load(east_path, id: id)
  end

  def archive(order: %w[west east])
    @archive_instances ||= {}
    @archive_instances[order] ||=
      MIME::Types::Archive.new(
        id: "test-archive",
        books: order.map { |name|
          case name
          when "west" then west_book
          when "east" then east_book
          end
        }
      )
  end

  it "stores a shared physical definition once while preserving both occurrences" do

    assert_equal 5, archive.count
    shared = archive.registry["application/x-gsb-shared"]
    assert_equal 1, shared.size

    shared_definitions = archive.shared_definitions
    assert_equal 1, shared_definitions.size
    definition = shared_definitions.first
    assert_equal "application/x-gsb-shared", definition["content_type"]
    assert_equal true, definition["stored_once"]
    assert_equal [
      { "book_id" => "west", "number" => 1, "content_type" => "application/x-gsb-shared" },
      { "book_id" => "east", "number" => 1, "content_type" => "application/x-gsb-shared" }
    ], definition["occurrences"]

    provenance = archive.provenance(shared.first)
    assert_equal %w[west east], provenance.map { |entry| entry.book.id }
    assert_equal [1, 1], provenance.map(&:number)
  end

  it "covers extensions from every opened book in one deterministic index" do

    assert_equal ["application/x-gsb-shared"], archive.type_for("shr").map(&:to_s)
    assert_equal ["application/x-gsb-west"], archive.type_for("westcat").map(&:to_s)
    assert_equal ["application/x-gsb-east"], archive.type_for("eastcat").map(&:to_s)

    bundle = archive.type_for("bpk")
    assert_equal %w[application/x-gsb-bundle application/x-gsb-bundle], bundle.map(&:to_s)
    assert bundle.first.registered?
    assert_equal %w[bpk], bundle.first.extensions
    refute bundle.last.registered?
    assert_equal %w[bpk bp2], bundle.last.extensions

    assert_equal "application/x-gsb-bundle", archive.preferred("bpk").content_type
  end

  it "returns the same preferred result regardless of book opening order" do
    first_order = archive(order: %w[west east])
    reversed_order = archive(order: %w[east west])

    fingerprints = ->(arch) {
      arch.type_for("bpk").map { |type| MIME::Types::Book.fingerprint_type(type) }
    }

    assert_equal fingerprints.call(first_order), fingerprints.call(reversed_order)
    assert first_order.preferred("bpk").registered?
    assert reversed_order.preferred("bpk").registered?

    assert_equal JSON.pretty_generate(first_order.canonical_records),
      JSON.pretty_generate(reversed_order.canonical_records)
  end

  it "records counter queries with results and provenance on the work receipt" do
    archive.type_for("foo.bpk")
    archive["application/x-gsb-shared"]

    receipt = archive.receipt
    query_entries = receipt.query_entries
    assert_equal 2, query_entries.size

    bpk_entry = query_entries.first
    assert_equal({ "type_for" => "foo.bpk" }, bpk_entry.action)
    assert_equal %w[application/x-gsb-bundle application/x-gsb-bundle], bpk_entry.result
    assert_includes bpk_entry.provenance,
      { "book_id" => "west", "number" => 2, "content_type" => "application/x-gsb-bundle" }
    assert_includes bpk_entry.provenance,
      { "book_id" => "east", "number" => 2, "content_type" => "application/x-gsb-bundle" }

    verification = archive.cross_check
    assert verification.ok?, verification.to_h.inspect
    assert_equal 2, verification.intake_checks.size
    assert verification.intake_checks.all?(&:ok?)
  end

  it "supports regexp and content-type queries through receipt actions" do
    archive[/x-gsb-(west|east)/]

    entry = archive.receipt.query_entries.last
    assert_equal({ "[]" => { "regexp" => "x-gsb-(west|east)" } }, entry.action)

    replayed = archive.execute(entry.action).map(&:to_s)
    assert_includes replayed, "application/x-gsb-west"
    assert_includes replayed, "application/x-gsb-east"
  end

  it "round-trips the complete archive through reopenable records" do
    archive.type_for("bpk")

    Dir.mktmpdir do |tmp|
      json_path = File.join(tmp, "archive.json")
      archive.write_json(json_path)

      reopened = MIME::Types::Archive.load_json(json_path)
      assert_equal archive.count, reopened.count
      assert_equal archive.type_for("bpk").map(&:to_s), reopened.type_for("bpk").map(&:to_s)
      assert_equal 1, reopened.shared_definitions.size
      assert reopened.book("west")
      assert reopened.book("east")
    end
  end

  it "adds one new book without touching existing books" do
    before = archive.books.map(&:id)

    new_book = archive.add_book(MIME::Types::Book.load(ledger_path, id: "ledger-new"))

    assert_equal %w[west east ledger-new], archive.books.map(&:id)
    assert_equal before, %w[west east]
    assert_equal ["application/x-gsb-ledger-new"], archive.type_for("newcat").map(&:to_s)
    assert_equal new_book.io["bytes"], File.size(ledger_path)

    open_entries = archive.receipt.entries.select { |entry| entry.kind == "open" }
    assert_equal %w[west east ledger-new], open_entries.map { |entry| entry.action["add_book"] }
  end

  it "exposes top-level convenience constants" do
    assert_equal MIME::Types::Archive, MIME::Archive
    assert_equal MIME::Types::Receipt, MIME::Receipt
    assert_equal MIME::Types::Reconciler, MIME::Reconciler
    assert_equal MIME::Types::Succession, MIME::Succession
    assert_kind_of MIME::Types::Archive, MIME::Types::Books.open(east_path)
  end
end

describe MIME::Types::Receipt do
  def books_dir
    File.expand_path("../fixture/books", __FILE__)
  end

  def receipt_path(name)
    File.join(books_dir, "receipts", name)
  end

  def archive
    MIME::Types::Archive.new(
      books: [
        MIME::Types::Book.load(File.join(books_dir, "counter-west.json"), id: "west"),
        MIME::Types::Book.load(File.join(books_dir, "counter-east.json"), id: "east")
      ]
    )
  end

  it "loads a historical receipt preserving checkpoint metadata" do
    receipt = MIME::Types::Receipt.load(receipt_path("receipt-ambiguous.json"))

    assert_equal "history-ambiguous", receipt.id
    assert_equal 2, receipt.entries.size
    first = receipt.entries.first
    assert_equal 1, first.seq
    assert_equal "query", first.kind
    assert_equal "counter-receipt", first.meta["checkpoint"]
    assert_equal ["application/x-gsb-bundle"], first.result
  end

  it "reports drift when an old receipt is replayed on the current multi-book archive" do
    receipt = MIME::Types::Receipt.load(receipt_path("receipt-ambiguous.json"))
    verification = receipt.verify(archive)

    refute verification.ok?
    bpk_check = verification.checks.first
    refute bpk_check.ok?
    assert_equal ["application/x-gsb-bundle"], bpk_check.expected
    assert_equal %w[application/x-gsb-bundle application/x-gsb-bundle], bpk_check.current

    shared_check = verification.checks.last
    assert shared_check.ok?
  end

  it "raises from verify! when replay does not match" do
    receipt = MIME::Types::Receipt.load(receipt_path("receipt-ambiguous.json"))
    assert_raises MIME::Types::Receipt::VerificationError do
      receipt.verify!(archive)
    end
  end

  it "checks open and category intake actions against the current books" do
    receipt = MIME::Types::Receipt.new(id: "intake-check")
    receipt.record("open", action: { "add_book" => "west" }, result: { "entries" => 3 })
    receipt.record("open", action: { "add_book" => "missing-counter" }, result: { "entries" => 1 })

    verification = receipt.verify(archive)

    assert_equal 2, verification.intake_checks.size
    assert verification.intake_checks.first.ok?
    refute verification.intake_checks.last.ok?
    assert_includes verification.intake_checks.last.error, "not present"
    refute verification.ok?
  end

  it "round-trips through JSON and aggregates read and issue burden" do
    receipt = MIME::Types::Receipt.new(id: "burden", clock: -> { "2026-12-11T00:00:00Z" })
    receipt.record("open", action: { "add_book" => "west" }, io: { "path" => "/books/west.json", "bytes" => 100, "reads" => 1, "records" => 3 })
    receipt.record("query", action: { "type_for" => "bpk" }, result: ["application/x-gsb-bundle", "application/x-gsb-bundle"])
    receipt.record("query", action: { "type_for" => "shr" }, result: ["application/x-gsb-shared"])

    Dir.mktmpdir do |tmp|
      path = File.join(tmp, "receipt.json")
      receipt.write(path)
      reloaded = MIME::Types::Receipt.load(path)

      assert_equal 3, reloaded.entries.size
      assert_equal "2026-12-11T00:00:00Z", reloaded.entries.first.at

      stats = reloaded.stats
      assert_equal 1, stats["books_opened"]
      assert_equal 1, stats["files_read"]
      assert_equal 100, stats["bytes_read"]
      assert_equal 3, stats["records_read"]
      assert_equal 2, stats["queries"]
      assert_equal 3, stats["items_issued"]
    end
  end
end

describe MIME::Types::Reconciler do
  def books_dir
    File.expand_path("../fixture/books", __FILE__)
  end

  def west_path
    File.join(books_dir, "counter-west.json")
  end

  def east_path
    File.join(books_dir, "counter-east.json")
  end

  def receipt_path(name)
    File.join(books_dir, "receipts", name)
  end

  def books
    [
      MIME::Types::Book.load(west_path, id: "west"),
      MIME::Types::Book.load(east_path, id: "east")
    ]
  end

  it "adopts the evidenced common history for the unique/shared receipt" do
    outcome = MIME::Types::Reconciler.reconcile(
      books: books,
      receipt: receipt_path("receipt-common.json")
    )

    assert_kind_of MIME::Types::Succession::Adopted, outcome
    assert outcome.adopted?
    assert_equal 5, outcome.archive.count

    statuses = outcome.evidence.map { |entry| [entry["seq"], entry["status"]] }.to_h
    assert_equal "common", statuses[1]
    assert_equal "unique", statuses[2]
    assert_equal "unique", statuses[3]

    json = JSON.parse(outcome.to_json)
    assert_equal "adopted", json["status"]
    assert_equal 1, json["archive"]["shared_definitions"].size
  end

  it "returns two complete reopenable alternatives for the ambiguous receipt" do
    receipt = MIME::Types::Receipt.load(receipt_path("receipt-ambiguous.json"))
    archive = MIME::Types::Archive.new(books: books)
    outcome = MIME::Types::Reconciler.new(archive, receipt).reconcile

    assert_kind_of MIME::Types::Succession::Ambiguous, outcome
    assert outcome.ambiguous?
    assert_equal 2, outcome.alternatives.size
    assert_equal %w[east west], outcome.alternatives.map(&:label).sort

    west_alternative = outcome.alternatives.find { |alternative| alternative.label == "west" }
    east_alternative = outcome.alternatives.find { |alternative| alternative.label == "east" }

    assert_equal 3, west_alternative.book.types.size
    assert_equal 3, east_alternative.book.types.size

    Dir.mktmpdir do |tmp|
      written = outcome.write_alternatives(tmp)
      assert_equal 2, written.size

      reopened_west = MIME::Types::Book.load(
        File.join(tmp, "alternative-west.json"), id: "west"
      )
      reopened_east = MIME::Types::Book.load(
        File.join(tmp, "alternative-east.json"), id: "east"
      )

      west_chosen = reopened_west.type_for("bpk").first
      east_chosen = reopened_east.type_for("bpk").first

      assert west_chosen.registered?
      assert_equal %w[bpk], west_chosen.extensions
      assert_equal "bpk", west_chosen.preferred_extension

      refute east_chosen.registered?
      assert_equal %w[bpk bp2], east_chosen.extensions
      assert_equal "bp2", east_chosen.preferred_extension
    end

    json = JSON.parse(outcome.to_json)
    assert_equal "ambiguous", json["status"]
    assert_equal 2, json["alternatives"].size
    json["alternatives"].each { |alternative| assert_equal 3, alternative["complete_catalog"].size }

    second_run = MIME::Types::Reconciler.reconcile(books: books, receipt: receipt_path("receipt-ambiguous.json"))
    assert_equal outcome.to_json, second_run.to_json
  end

  it "reports incompatibility when no book reproduces the receipt" do
    outcome = MIME::Types::Reconciler.reconcile(
      books: books,
      receipt: receipt_path("receipt-incompatible.json")
    )

    assert_kind_of MIME::Types::Succession::Incompatible, outcome
    assert outcome.incompatible?
    assert_equal 1, outcome.reasons.size
    assert_equal 1, outcome.reasons.first["seq"]
    assert_includes outcome.reasons.first["reason"], "No opened book"

    error = assert_raises MIME::Types::Succession::IncompatibleHistory do
      MIME::Types::Reconciler.reconcile!(books: books, receipt: receipt_path("receipt-incompatible.json"))
    end
    assert_kind_of MIME::Types::Succession::Incompatible, error.outcome

    json = JSON.parse(outcome.to_json)
    assert_equal "incompatible", json["status"]
  end

  it "accepts path lists and hash receipts through the convenience entry point" do
    outcome = MIME::Types::Reconciler.reconcile(
      books: [west_path, east_path],
      receipt: JSON.parse(File.read(receipt_path("receipt-ambiguous.json")))
    )

    assert_kind_of MIME::Types::Succession::Ambiguous, outcome
    assert_equal 2, outcome.alternatives.size
  end
end

describe MIME::Types::Ledger do
  def books_dir
    File.expand_path("../fixture/books", __FILE__)
  end

  def west_path
    File.join(books_dir, "counter-west.json")
  end

  def east_path
    File.join(books_dir, "counter-east.json")
  end

  def ledger_path
    File.join(books_dir, "ledger-new.json")
  end

  it "reads each verified book once and never reopens a cached source when appending" do
    ledger = MIME::Types::Ledger.new

    ledger.add_book(west_path, id: "west")
    ledger.add_book(east_path, id: "east")
    burden = ledger.read_burden

    assert_equal 2, burden["books_opened"]
    assert_equal 2, burden["files_read"]
    assert_equal 6, burden["records_read"]
    assert_equal File.size(west_path) + File.size(east_path), burden["bytes_read"]
    assert ledger.verified?(west_path)

    cached = ledger.add_book(west_path, id: "west")
    assert_equal "west", cached.id
    assert_equal 2, ledger.read_burden["books_opened"]

    ledger.add_book(ledger_path, id: "ledger-new")
    burden_after = ledger.read_burden
    assert_equal 3, burden_after["books_opened"]
    assert_equal 7, burden_after["records_read"]
    assert_equal %w[west east ledger-new], ledger.archive.books.map(&:id)
  end

  it "appends one independent category without reading a source book" do
    ledger = MIME::Types::Ledger.new
    ledger.add_book(west_path, id: "west")

    category = ledger.add_category(
      "application/x-gsb-extra-category",
      %w[extracat],
      registered: true
    )

    assert_equal 1, category.entries.size
    assert_equal 0, category.io["reads"]
    assert_equal ["application/x-gsb-extra-category"],
      ledger.archive.type_for("extracat").map(&:to_s)
    assert_equal 2, ledger.archive.books.size
    assert_equal 1, ledger.read_burden["intakes"]
  end

  it "persists a verification manifest" do
    Dir.mktmpdir do |tmp|
      manifest_path = File.join(tmp, "ledger-manifest.json")
      ledger = MIME::Types::Ledger.new(manifest_path: manifest_path)
      ledger.add_book(west_path, id: "west")
      ledger.save_manifest

      manifest = JSON.parse(File.read(manifest_path))
      assert_includes manifest.keys, File.expand_path(west_path)
      assert_equal "west", manifest[File.expand_path(west_path)]["id"]

      reloaded = MIME::Types::Ledger.new(manifest_path: manifest_path)
      assert_equal "west", reloaded.manifest[File.expand_path(west_path)]["id"]
    end
  end
end
