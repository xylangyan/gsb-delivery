require_relative "test_helper"
require "tmpdir"

class LabelSequenceHandoffTest < Minitest::Test
  def setup
    [conn2].each do |conn|
      conn.exec(<<~SQL)
        DROP TABLE IF EXISTS public.lh_a_occ, public.lh_b_occ,
          public.lh_orders, public.lh_invoices, public.lh_receipts CASCADE;
        DROP SEQUENCE IF EXISTS public.lh_seq_a, public.lh_seq_b, public.lh_seq_cached CASCADE;
      SQL
      conn.exec(<<~SQL)
        CREATE SEQUENCE public.lh_seq_a INCREMENT 2 MINVALUE 1 MAXVALUE 12 START 2 CACHE 1 NO CYCLE;
        CREATE SEQUENCE public.lh_seq_b INCREMENT 3 MINVALUE 1 MAXVALUE 12 START 3 CACHE 1 NO CYCLE;

        CREATE TABLE public.lh_a_occ (label_id bigint);
        INSERT INTO public.lh_a_occ VALUES (4);
        CREATE TABLE public.lh_b_occ (label_id bigint);
        INSERT INTO public.lh_b_occ VALUES (9);

        CREATE TABLE public.lh_orders (id bigint);
        CREATE TABLE public.lh_invoices (id bigint);
        CREATE TABLE public.lh_receipts (id bigint);
      SQL
    end
  end

  def teardown
    conn2.exec(<<~SQL)
      DROP TABLE IF EXISTS public.lh_a_occ, public.lh_b_occ,
        public.lh_orders, public.lh_invoices, public.lh_receipts CASCADE;
      DROP SEQUENCE IF EXISTS public.lh_seq_a, public.lh_seq_b, public.lh_seq_cached CASCADE;
    SQL
  end

  def test_plan_only_prints_windows_without_touching_sequences
    with_manifest(valid_manifest) do |path|
      before = sequence_state("lh_seq_a")
      output = assert_works "--label-handoff-plan #{path} --to pgsync_test2"
      assert_match "public.lh_seq_a: start 8", output
      assert_match "public.lh_seq_b: start 3", output
      assert_equal before, sequence_state("lh_seq_a")
    end
  end

  def test_apply_positions_sequences_to_the_planned_starts
    with_manifest(valid_manifest) do |path|
      assert_works "--label-handoff #{path} --to pgsync_test2"

      assert_equal [8, 10], 2.times.map { nextval("lh_seq_a") }
      assert_equal [3, 6], 2.times.map { nextval("lh_seq_b") }
    end
  end

  def test_apply_uses_real_next_value_not_setval_return
    with_manifest(valid_manifest) do |path|
      output = assert_works "--label-handoff #{path} --to pgsync_test2"
      # a failed internal verification would abort the command instead
      assert_match "start 8", output
      assert_equal 8, nextval("lh_seq_a")
    end
  end

  def test_cached_sequence_is_rejected_before_any_change
    conn2.exec("CREATE SEQUENCE public.lh_seq_cached INCREMENT 1 MINVALUE 1 MAXVALUE 12 START 1 CACHE 20 NO CYCLE")
    before = sequence_state("lh_seq_cached")
    manifest = valid_manifest
    manifest["sequences"] << {
      "sequence" => "public.lh_seq_cached",
      "guarantee" => 1,
      "claims" => [{"table" => "public.lh_receipts", "count" => 1}],
      "occupancy" => [],
      "reserved" => []
    }

    with_manifest(manifest) do |path|
      assert_error "CACHE 20", "--label-handoff #{path} --to pgsync_test2"
      assert_equal before, sequence_state("lh_seq_cached")
      assert_equal before, sequence_state("lh_seq_a")
    end
  end

  def test_reserved_eight_to_ten_makes_handoff_unsignable_and_leaves_state_untouched
    manifest = valid_manifest
    manifest["sequences"].first["reserved"] = [[8, 10]]
    before = sequence_state("lh_seq_a")

    with_manifest(manifest) do |path|
      assert_error "No feasible label handoff", "--label-handoff #{path} --to pgsync_test2"
      assert_equal before, sequence_state("lh_seq_a")
      assert_equal false, sequence_state("lh_seq_a")["is_called"]
    end
  end

  def test_explains_which_occupancy_blocked_the_earlier_start
    with_manifest(valid_manifest) do |path|
      output = assert_works "--label-handoff-plan #{path} --to pgsync_test2"
      assert_match "Rejected earlier starts", output
      assert_match "blocks 4..4", output
    end
  end

  private

  def valid_manifest
    {
      "label_domain" => "warehouse-a",
      "write_stopped" => true,
      "no_cached_sessions" => true,
      "sequences" => [
        {
          "sequence" => "public.lh_seq_a",
          "guarantee" => 2,
          "claims" => [
            {"table" => "public.lh_orders", "count" => 1},
            {"table" => "public.lh_invoices", "count" => 1}
          ],
          "occupancy" => [{"table" => "public.lh_a_occ", "column" => "label_id"}],
          "reserved" => []
        },
        {
          "sequence" => "public.lh_seq_b",
          "guarantee" => 2,
          "claims" => [{"table" => "public.lh_receipts", "count" => 2}],
          "occupancy" => [{"table" => "public.lh_b_occ", "column" => "label_id"}],
          "reserved" => []
        }
      ]
    }
  end

  def with_manifest(hash)
    Dir.mktmpdir do |dir|
      path = File.join(dir, "handoff.yml")
      File.write(path, YAML.dump(hash))
      yield path
    end
  end

  def sequence_state(name)
    conn2.exec("SELECT last_value, is_called FROM public.#{name}").first
  end

  def nextval(name)
    conn2.exec("SELECT nextval('public.#{name}') AS v").first["v"]
  end
end
