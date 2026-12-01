# frozen_string_literal: true

# Self-contained acceptance suite for the GSB1109 night-tally receipt feature.
# Runs with the task bundle only (active_record + sqlite3 + the local gem):
#
#   BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby test/sqlite3/receipts_acceptance_test.rb
#
# It does not require test/test_helper.rb, whose full development dependency set
# (mocha, factory_bot, ...) is not part of the runtime bundle.

require "bundler/setup"
require "active_record"
require "sqlite3"
require "minitest/autorun"

$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))
require "activerecord-import"

DB_PATH = File.join(Dir.tmpdir, "gsb1109_receipts_acceptance_#{Process.pid}.db")
File.unlink(DB_PATH) rescue nil
File.unlink("#{DB_PATH}-wal") rescue nil
File.unlink("#{DB_PATH}-shm") rescue nil

ActiveRecord::Base.establish_connection(adapter: "sqlite3", database: DB_PATH)

class LocationCorrection < ActiveRecord::Base
  self.table_name = "location_corrections"
end

class FailureLocation < ActiveRecord::Base
  self.table_name = "failure_locations"
end

COLUMNS = %i[zone item_no revision quantity retired_at].freeze

RECEIPT_CONFIG = {
  revision_column: :revision,
  key_columns: %i[zone item_no],
  collations: { item_no: :nocase },
  active_predicate: "retired_at IS NULL"
}.freeze

# The signed-order correction list from the task statement, in original order:
# A3 r6 (qty unchanged), a3 r5 (stale against the just-written r6),
# new B7 r1, A3 r7, duplicate B7 r1.
ORIGINAL_ROWS = [
  ["Z1", "A3", 6, 100, nil],
  ["Z1", "a3", 5, 100, nil],
  ["Z1", "B7", 1, 7, nil],
  ["Z1", "A3", 7, 100, nil],
  ["Z1", "B7", 1, 7, nil]
].freeze

# Swapping the original order of the r5 (a3) and r6 (A3) items.
SWAPPED_ROWS = [
  ["Z1", "a3", 5, 100, nil],
  ["Z1", "A3", 6, 100, nil],
  ["Z1", "B7", 1, 7, nil],
  ["Z1", "A3", 7, 100, nil],
  ["Z1", "B7", 1, 7, nil]
].freeze

class ReceiptsAcceptanceTest < Minitest::Test
  def setup
    conn.execute("DROP TABLE IF EXISTS location_corrections")
    conn.execute <<~SQL
      CREATE TABLE location_corrections (
        id integer primary key autoincrement,
        zone text not null,
        item_no text not null,
        revision integer not null,
        quantity integer not null default 0,
        retired_at datetime
      )
    SQL
    conn.execute <<~SQL
      CREATE UNIQUE INDEX idx_location_corrections_active_key
        ON location_corrections (zone, item_no COLLATE NOCASE)
        WHERE retired_at IS NULL
    SQL

    # Pre-existing state from the acceptance brief: a retired lowercase a3 and an
    # in-use uppercase A3 at revision 4 in Z1, plus an unrelated in-use A3 in Z2.
    conn.execute(
      "INSERT INTO location_corrections (zone, item_no, revision, quantity, retired_at) " \
      "VALUES ('Z1', 'a3', 3, 1, '2026-11-30 22:00:00')"
    )
    conn.execute(
      "INSERT INTO location_corrections (zone, item_no, revision, quantity) " \
      "VALUES ('Z1', 'A3', 4, 100)"
    )
    conn.execute(
      "INSERT INTO location_corrections (zone, item_no, revision, quantity) " \
      "VALUES ('Z2', 'A3', 9, 5)"
    )

    @retired_id = active_or_retired_id("Z1", "a3", retired: true)
    @active_a3_id = active_or_retired_id("Z1", "A3", retired: false)
    @other_zone_a3_id = active_or_retired_id("Z2", "A3", retired: false)
    assert_equal 1, @retired_id, "retired a3 should be the first seeded row"
    assert_equal 2, @active_a3_id, "active A3 should be the second seeded row"
    assert_equal 3, @other_zone_a3_id, "Z2 A3 should be the third seeded row"
  end

  def teardown
    conn.execute("DROP TABLE IF EXISTS failure_locations")
  end

  # The core acceptance matrix: original order under every batch split size,
  # plus the revision-5/6 order swap. Receipts and final data must be identical
  # across batch sizes and the swap must be reflected in turn-time revisions.
  def test_prompt_acceptance_matrix
    signature_sets = {}
    b7_ids = {}

    [nil, 1, 2, 3, 5, 10].each do |batch_size|
      setup # rebuild the seeded world for each split
      result = import_rows(ORIGINAL_ROWS, batch_size)
      receipts = result.receipts

      assert_equal 5, receipts.size, "one receipt per input position"
      assert_equal [1, 2, 3, 4, 5], receipts.map(&:position)
      assert_equal %i[updated skipped inserted updated skipped], receipts.map(&:status)

      expected = [
        receipt_expectation(0, :updated, @active_a3_id, incoming: 6, current: 4, written: 6),
        receipt_expectation(1, :skipped, @active_a3_id, incoming: 5, current: 6),
        receipt_expectation(2, :inserted, nil, incoming: 1, current: nil, written: 1),
        receipt_expectation(3, :updated, @active_a3_id, incoming: 7, current: 6, written: 7),
        receipt_expectation(4, :skipped, nil, incoming: 1, current: 1)
      ]

      receipts.each_with_index do |receipt, index|
        exp = expected[index]
        assert_equal exp[:index], receipt.index
        assert_equal exp[:status], receipt.status, "position #{index}: status"
        assert_equal exp[:incoming], receipt.incoming_revision, "position #{index}: incoming"
        assert_expected_value exp[:current], receipt.current_revision, "position #{index}: turn-time revision"
        assert_expected_value exp[:written], receipt.written_revision, "position #{index}: written revision"

        # Every receipt carries the matched in-database primary key, re-checked
        # against the live table through the NOCASE partial-index predicate.
        live_id = live_active_id(receipt.key["zone"], receipt.key["item_no"])
        if receipt.status == :inserted && index == 2
          assert_nil exp[:id]
          b7_ids[batch_size || :default] = receipt.id
          assert_equal live_id, receipt.id, "insert receipt must report the new PK"
        elsif receipt.status == :skipped && index == 4
          assert_equal b7_ids[:default] || live_id, receipt.id
          assert_equal live_id, receipt.id, "duplicate B7 skip must match the inserted B7 PK"
        else
          assert_equal exp[:id], receipt.id, "position #{index}: matched PK"
          assert_equal exp[:id], live_id, "position #{index}: PK agrees with re-query"
        end

        # The receipt's written revision is auditable two ways: the engine
        # cross-checked every RETURNING row against the receipt while writing,
        # and the aggregated RETURNING trail below lists the revision each
        # physical write actually set, in write order.
      end

      written_receipts = receipts.select(&:written?)
      assert_equal written_receipts.map(&:written_revision),
                   result.results.map { |row| row["_ar_returned_rev"] },
                   "RETURNING trail must match every receipt's written revision"
      assert_equal written_receipts.map(&:id), result.ids,
                   "Result.ids must be the returned primary keys in write order"

      assert_final_world_original!
      signature_sets[batch_size || :default] = receipts.map { |r| receipt_signature(r) }
    end

    # Batch-split invariance: receipts are identical regardless of batch_size.
    baseline = signature_sets[:default]
    signature_sets.each do |label, signature|
      assert_equal baseline, signature, "receipts differ for batch_size=#{label}"
    end

    # Swapped r5/r6 order: the receipts must show the revision that was actually
    # current when each swapped item reached its turn.
    [nil, 1, 2, 4].each do |batch_size|
      setup
      result = import_rows(SWAPPED_ROWS, batch_size)
      receipts = result.receipts

      assert_equal %i[updated updated inserted updated skipped], receipts.map(&:status)
      swapped_expectations = [
        [0, :updated, @active_a3_id, 5, 4, 5],
        [1, :updated, @active_a3_id, 6, 5, 6],
        [2, :inserted, nil, 1, nil, 1],
        [3, :updated, @active_a3_id, 7, 6, 7],
        [4, :skipped, nil, 1, 1, nil]
      ]
      receipts.each_with_index do |receipt, index|
        exp_index, exp_status, exp_id, incoming, current, written = swapped_expectations[index]
        assert_equal exp_index, receipt.index
        assert_equal exp_status, receipt.status
        assert_equal incoming, receipt.incoming_revision
        assert_expected_value current, receipt.current_revision,
                              "swapped position #{index} must reflect the turn-time DB revision"
        assert_expected_value written, receipt.written_revision
        assert_equal live_active_id(receipt.key["zone"], receipt.key["item_no"]), receipt.id
        if exp_id
          assert_equal exp_id, receipt.id, "swapped position #{index}: matched seed PK"
        end
      end

      assert_final_world_original!
    end
  end

  # A later physical batch failing must roll the whole import back: no earlier
  # batch survives and no receipt result is handed back as success.
  def test_later_batch_database_error_aborts_entire_import
    conn.execute("DROP TABLE IF EXISTS failure_locations")
    conn.execute <<~SQL
      CREATE TABLE failure_locations (
        id integer primary key autoincrement,
        zone text not null,
        item_no text not null,
        revision integer not null,
        quantity integer not null CHECK (quantity >= 0),
        retired_at datetime
      )
    SQL
    conn.execute <<~SQL
      CREATE UNIQUE INDEX idx_failure_active_key
        ON failure_locations (zone, item_no COLLATE NOCASE) WHERE retired_at IS NULL
    SQL
    conn.execute(
      "INSERT INTO failure_locations (zone, item_no, revision, quantity) VALUES ('ZF', 'F1', 1, 10)"
    )
    seeded_f1_id = conn.select_value("SELECT id FROM failure_locations WHERE item_no = 'F1'")

    rows = [
      ["ZF", "F1", 2, 10, nil],   # batch 1: update seeded F1 (would change rev 1 -> 2)
      ["ZF", "F2", 1, 20, nil],   # batch 1: insert F2
      ["ZF", "F3", 1, 30, nil],   # batch 2: insert F3
      ["ZF", "F4", 1, -5, nil]    # batch 2: violates CHECK(quantity >= 0)
    ]

    error = assert_raises(ActiveRecord::StatementInvalid) do
      FailureLocation.import(
        COLUMNS, rows, validate: false, batch_size: 2,
        receipts: failure_receipt_config
      )
    end
    assert_match(/CHECK|constraint|constraint failed/i, error.message)

    # Whole import is uncommitted: the seeded row is unchanged and no correction
    # from either physical batch is visible.
    assert_equal 1, FailureLocation.count
    reloaded = FailureLocation.find(seeded_f1_id)
    assert_equal 1, reloaded.revision, "earlier batch update must be rolled back"
    assert_equal 10, reloaded.quantity
    assert_nil FailureLocation.where(item_no: "F2").first
    assert_nil FailureLocation.where(item_no: "F3").first
    assert_nil FailureLocation.where(item_no: "F4").first
  end

  # Calls that do not opt into receipts keep returning the historical import
  # statistics and use the ordinary batched entry.
  def test_legacy_import_statistics_unchanged
    result = LocationCorrection.import(
      %i[zone item_no revision quantity],
      [
        ["ZL", "X1", 1, 1],
        ["ZL", "X2", 2, 2],
        ["ZL", "X3", 3, 3]
      ],
      validate: false,
      batch_size: 2
    )

    assert_nil result.receipts
    assert_nil result.row_receipts
    assert_equal 2, result.num_inserts, "two batch slices -> two insert statements"
    assert_equal [], result.ids
    assert_equal [], result.results
    assert_equal 6, LocationCorrection.count, "3 seeded + 3 legacy rows"

    # The ordinary non-receipt SQLite write path (here INSERT ... ON CONFLICT
    # DO NOTHING via :ignore) still goes through the refactored insert_many.
    ignored = LocationCorrection.import(
      %i[zone item_no revision quantity],
      [["Z1", "A3", 99, 1]],
      validate: false,
      ignore: true
    )
    assert_nil ignored.receipts
    assert_equal 6, LocationCorrection.count, "conflicting legacy row is ignored"
    assert_equal 4, LocationCorrection.where(id: @active_a3_id).first.revision,
                 "ignored import must not change the seeded revision"
  end

  # Receipts are usable through the documented reader methods and hash-like access,
  # and the feature is reachable via the descriptive option aliases.
  def test_receipt_accessors_and_option_aliases
    result = LocationCorrection.import(
      COLUMNS,
      [["Z1", "C1", 1, 9, nil]],
      validate: false,
      row_receipts: RECEIPT_CONFIG
    )
    receipt = result.row_receipts.first
    assert_equal :inserted, receipt.status
    assert_equal :inserted, receipt.action
    assert_equal :inserted, receipt.result
    assert_equal :inserted, receipt.kind
    assert_equal :inserted, receipt[:status]
    assert_equal :inserted, receipt["status"]
    assert_equal :inserted, receipt[:result]
    assert_equal 0, receipt.index
    assert_equal 1, receipt.position
    assert_equal 0, receipt.sequence
    assert_equal 0, receipt[:sequence]
    assert_equal receipt.id, receipt["id"]
    assert_equal receipt.id, receipt.primary_key
    assert_equal receipt.id, receipt.pk
    assert_equal receipt.id, receipt[:matched_id]
    assert receipt.inserted?
    assert_equal 1, receipt.revision
    assert_equal 1, receipt[:revision]
    assert_equal 1, receipt[:written_revision]
    assert_equal 1, receipt["written_revision"]
    assert_equal %w[zone item_no], receipt.key.keys
  end

  # Hash-object input goes through the same ordered receipt engine.
  def test_hash_input_form
    hashes = [
      { zone: "ZH", item_no: "H1", revision: 1, quantity: 4, retired_at: nil },
      { zone: "ZH", item_no: "h1", revision: 0, quantity: 4, retired_at: nil }
    ]
    result = LocationCorrection.import(hashes, validate: false, receipts: RECEIPT_CONFIG)
    assert_equal %i[inserted skipped], result.receipts.map(&:status)
    assert_equal result.receipts[0].id, result.receipts[1].id
    assert_equal 1, LocationCorrection.where("zone = 'ZH' AND item_no COLLATE NOCASE = 'H1' AND retired_at IS NULL").count
  end

  # When collations and the partial-index predicate are omitted, the engine reads
  # them from the backing unique index in the SQLite catalog.
  def test_config_defaults_are_derived_from_partial_index
    minimal_config = { revision_column: :revision, key_columns: %i[zone item_no] }
    result = LocationCorrection.import(
      COLUMNS,
      [
        ["Z1", "A3", 6, 100, nil],
        ["Z1", "a3", 5, 100, nil]
      ],
      validate: false,
      receipts: minimal_config
    )

    assert_equal %i[updated skipped], result.receipts.map(&:status)
    assert_equal @active_a3_id, result.receipts[0].id
    assert_equal 4, result.receipts[0].current_revision
    assert_equal 6, result.receipts[0].written_revision
    # The lowercase r5 item matches the in-use A3 now at revision 6, not the
    # retired lowercase a3 row (which stays at revision 3).
    assert_equal @active_a3_id, result.receipts[1].id
    assert_equal 6, result.receipts[1].current_revision
    assert_equal 3, LocationCorrection.find(@retired_id).revision
    assert_equal 6, LocationCorrection.find(@active_a3_id).revision
  end

  private

  def conn
    ActiveRecord::Base.connection
  end

  def failure_receipt_config
    {
      revision_column: :revision,
      key_columns: %i[zone item_no],
      collations: { item_no: :nocase },
      active_predicate: "retired_at IS NULL"
    }
  end

  def import_rows(rows, batch_size)
    options = { validate: false, receipts: RECEIPT_CONFIG }
    options[:batch_size] = batch_size if batch_size
    LocationCorrection.import(COLUMNS, rows, options)
  end

  def receipt_expectation(index, status, id, incoming:, current: nil, written: nil)
    { index: index, status: status, id: id, incoming: incoming, current: current, written: written }
  end

  def assert_expected_value(expected, actual, message = nil)
    if expected.nil?
      assert_nil actual, message
    else
      assert_equal expected, actual, message
    end
  end

  def receipt_signature(receipt)
    [
      receipt.index, receipt.position, receipt.status, receipt.id,
      receipt.incoming_revision, receipt.current_revision, receipt.written_revision
    ]
  end

  def active_or_retired_id(zone, item_no, retired:)
    predicate = retired ? "retired_at IS NOT NULL" : "retired_at IS NULL"
    sql = "SELECT id FROM location_corrections " \
          "WHERE zone = #{conn.quote(zone)} AND item_no COLLATE NOCASE = #{conn.quote(item_no)} " \
          "AND #{predicate} LIMIT 1"
    conn.select_value(sql)
  end

  def live_active_id(zone, item_no)
    sql = "SELECT id FROM location_corrections " \
          "WHERE zone = #{conn.quote(zone)} AND item_no COLLATE NOCASE = #{conn.quote(item_no)} " \
          "AND retired_at IS NULL LIMIT 1"
    conn.select_value(sql)
  end

  def assert_final_world_original!
    # The partial unique index is present with NOCASE and the retirement predicate.
    index_sql = conn.select_value(
      "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_location_corrections_active_key'"
    )
    assert_match(/item_no\s+COLLATE\s+NOCASE/i, index_sql)
    assert_match(/WHERE\s+retired_at IS NULL/i, index_sql)

    # The in-use Z1 A3 row is the original seed primary key, now at revision 7
    # with its (unchanged) quantity, and still in use.
    active = LocationCorrection.find(@active_a3_id)
    assert_equal "A3", active.item_no
    assert_equal "Z1", active.zone
    assert_equal 7, active.revision
    assert_equal 100, active.quantity, "A3 old/new quantity were deliberately equal"
    assert_nil active.retired_at

    active_count = conn.select_value(
      "SELECT COUNT(*) FROM location_corrections " \
      "WHERE zone = 'Z1' AND item_no COLLATE NOCASE = 'A3' AND retired_at IS NULL"
    )
    assert_equal 1, active_count, "partial unique index keeps one in-use A3 per zone/key"

    # The new B7 location exists exactly once at revision 1.
    b7 = LocationCorrection.where("zone = 'Z1' AND item_no = 'B7' AND retired_at IS NULL").first
    refute_nil b7
    assert_equal 1, b7.revision
    assert_equal 7, b7.quantity

    # The retired lowercase a3 row is still there and queryable, untouched.
    retired = LocationCorrection.find(@retired_id)
    assert_equal "a3", retired.item_no
    assert_equal 3, retired.revision
    assert_equal 1, retired.quantity
    refute_nil retired.retired_at

    # The other zone's A3 never participates in the Z1 corrections.
    other = LocationCorrection.find(@other_zone_a3_id)
    assert_equal "Z2", other.zone
    assert_equal "A3", other.item_no
    assert_equal 9, other.revision
    assert_equal 5, other.quantity
    assert_nil other.retired_at

    # Four rows total: three seeds + the one new B7; updates never add rows.
    assert_equal 4, LocationCorrection.count

    # The in-database partial constraint really rejects a second active same-key row.
    assert_raises(ActiveRecord::StatementInvalid) do
      conn.execute(
        "INSERT INTO location_corrections (zone, item_no, revision, quantity) " \
        "VALUES ('Z1', 'a3', 99, 1)"
      )
    end
    # ...while a further retired same-key row is allowed by the partial index.
    conn.execute(
      "INSERT INTO location_corrections (zone, item_no, revision, quantity, retired_at) " \
      "VALUES ('Z1', 'A3', 80, 1, '2026-12-01 00:00:00')"
    )
    assert_equal 5, LocationCorrection.count
    conn.execute("DELETE FROM location_corrections WHERE revision = 80")
    assert_equal 4, LocationCorrection.count
  end
end

Minitest.after_run do
  File.unlink(DB_PATH) rescue nil
  File.unlink("#{DB_PATH}-wal") rescue nil
  File.unlink("#{DB_PATH}-shm") rescue nil
end
