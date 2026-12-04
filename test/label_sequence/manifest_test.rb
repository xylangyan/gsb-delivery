require "minitest/autorun"
require_relative "../../lib/pgsync"

module PgSync
  module LabelSequence
    class ManifestTest < Minitest::Test
      def valid_raw
        {
          "label_domain" => "warehouse-a",
          "write_stopped" => true,
          "no_cached_sessions" => true,
          "sequences" => [
            {
              "sequence" => "public.seq_a",
              "guarantee" => 2,
              "claims" => [
                {"table" => "public.orders", "count" => 1},
                {"table" => "public.invoices", "count" => 1}
              ],
              "occupancy" => [{"table" => "public.orders", "column" => "label_id"}],
              "reserved" => [[8, 10]]
            }
          ]
        }
      end

      def test_loads_entries_in_order
        manifest = Manifest.new(valid_raw)
        assert_equal "warehouse-a", manifest.label_domain
        assert_equal ["public.seq_a"], manifest.order

        entry = manifest.entries.first
        assert_equal "public.seq_a", entry.key
        assert_equal 2, entry.guarantee
        assert_equal ["public.orders", "public.invoices"], entry.claims.map(&:table)
        assert_equal [NumberRange.new(8, 10)], entry.reserved_ranges
        assert_equal "public.orders", entry.occupancy_sources.first.table
      end

      def test_requires_write_stopped
        raw = valid_raw.merge("write_stopped" => false)
        error = assert_raises(LabelSequence::Error) { Manifest.new(raw) }
        assert_match "write-stopped", error.message
      end

      def test_requires_no_cached_sessions
        raw = valid_raw.merge("no_cached_sessions" => false)
        error = assert_raises(LabelSequence::Error) { Manifest.new(raw) }
        assert_match "cached", error.message
      end

      def test_claims_must_equal_guarantee
        raw = valid_raw
        raw["sequences"].first["claims"] = [{"table" => "public.orders", "count" => 1}]
        error = assert_raises(LabelSequence::Error) { Manifest.new(raw) }
        assert_match "claim counts", error.message
      end

      def test_rejects_unqualified_sequence
        raw = valid_raw
        raw["sequences"].first["sequence"] = "seq_a"
        error = assert_raises(LabelSequence::Error) { Manifest.new(raw) }
        assert_match "Fully qualify", error.message
      end

      def test_rejects_duplicate_physical_sequence
        raw = valid_raw
        raw["sequences"] << raw["sequences"].first.dup
        error = assert_raises(LabelSequence::Error) { Manifest.new(raw) }
        assert_match "more than once", error.message
      end

      def test_rejects_non_integer_reservation
        raw = valid_raw
        raw["sequences"].first["reserved"] = [["8", 10]]
        assert_raises(LabelSequence::Error) { Manifest.new(raw) }
      end

      def test_load_from_missing_file
        assert_raises(LabelSequence::Error) { Manifest.load("does/not/exist.yml") }
      end
    end
  end
end
