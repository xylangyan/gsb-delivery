# frozen_string_literal: true

require_relative "test_helper"

class LongFamilyTest < Minitest::Test
  def test_family_search_solves_crafted_21_item_batch_and_real_zip_verifies
    wo = load_fixture("long_family.json")
    search = Dispatch::FamilySearch.new(wo)
    plan = search.solve

    refute_nil plan, "FamilySearch must find a receipt-satisfying order"
    assert_equal wo.item_ids.size, plan.sequence.size
    assert_equal wo.item_ids.sort, plan.sequence.sort

    # The search plan's own replay must satisfy every receipt.
    assert plan.receipt_complete?

    path, dir = temp_zip_path("long.zip")
    begin
      seal = Dispatch::Verifier.seal(wo, plan.sequence, path)
      failures = seal.receipt_checks.reject { |check| check[:readable_at_signed_path] }
      assert_empty failures, failures.inspect
      assert_equal wo.item_ids.size, seal.reopened.size
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_family_ledger_compresses_long_numbered_segment_with_roles
    wo = load_fixture("long_family.json")
    plan = Dispatch::FamilySearch.new(wo).solve
    ledger = plan.replay.family_ledger
    main = ledger.summaries.find { |summary| summary.base_path == "long.tar.gz" }

    refute_nil main
    assert_equal 1, main.base_entries.size
    run = main.segments.find { |segment| segment.from == 1 && segment.to == 18 }
    refute_nil run, "counters 1..18 should compress into one segment"
    # Mixed roles inside the compressed run: duplicate files, implicit
    # directories of P2/P4/P6/P8 and literal files N5/N7/N9.
    roles = run.entries.map { |entry| [entry[:item_id], entry[:role]] }.to_h
    assert_equal :directory, roles["P2"]
    assert_equal :directory, roles["P8"]
    assert_equal :file, roles["N5"]
    assert_equal :file, roles["L12"]
  end

  def test_pure_40_duplicate_family_compresses_to_single_run_and_seals
    work_order = Dispatch::WorkOrder.new({
      "ticket" => "DUP40", "cost_mode" => "flat",
      "windows" => [{ "id" => "W", "label" => "w", "cost" => 1, "approval_index" => 0 }],
      "items" => 40.times.map do |index|
        {
          "id" => format("D%02d", index), "approval_index" => index,
          "requested" => "dup.tar.gz", "kind" => "file",
          "body" => format("dup original %02d\n", index),
          "receipt" => index.zero? ? "dup.tar.gz" : format("dup (%d).tar.gz", index)
        }
      end
    })

    replay = Dispatch::Replay.new
    work_order.items.each { |item| replay.place(item) }
    ledger = replay.family_ledger
    summary = ledger.summaries.first
    assert_equal 1, summary.segments.size
    assert_equal 1, summary.segments.first.from
    assert_equal 39, summary.segments.first.to

    path, dir = temp_zip_path("dup40.zip")
    begin
      seal = Dispatch::Verifier.seal(work_order, work_order.item_ids, path)
      assert_equal 40, seal.reopened.size
      assert seal.receipt_checks.all? { |check| check[:readable_at_signed_path] }
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_family_search_returns_nil_for_intrinsic_file_directory_collision
    wo = load_fixture("gsb1109-60178.json")
    search = Dispatch::FamilySearch.new(wo, node_limit: 50_000)
    assert_nil search.solve
  end
end
