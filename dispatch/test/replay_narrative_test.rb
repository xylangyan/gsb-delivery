# frozen_string_literal: true

require_relative "test_helper"

class ReplayNarrativeTest < Minitest::Test
  def load_ticket(name = "gsb1109-60178.json")
    load_fixture(name)
  end

  def place_sequence(work_order, sequence)
    replay = Dispatch::Replay.new
    sequence.each { |item_id| replay.place(work_order.item(item_id)) }
    replay
  end

  def test_bad_order_A_B_first_makes_B_steal_plan_1_and_rejects_C
    wo = load_ticket
    replay = place_sequence(wo, %w[A B C])

    events = replay.events
    a = events.find { |e| e.item_id == "A" }
    b = events.find { |e| e.item_id == "B" }
    c = events.find { |e| e.item_id == "C" }

    assert_equal "plan.tar.gz", a.hit
    assert_equal 1, a.registration_order
    assert_equal "plan (1).tar.gz", b.hit
    assert_equal 2, b.registration_order
    assert b.placed?

    assert c.rejected?
    assert_equal "ZipKit::PathSet::DirectoryClobbersFile", c.error_class
    assert_equal "plan (1).tar.gz", c.clash_path
    assert_equal "B", c.clash_occupant
    assert_equal :file, c.clash_role

    # The rejected C attempt must not occupy the namespace or consume a number.
    assert_nil replay.occupancy["plan (1).tar.gz/receipt.txt"]
    assert_equal %w[A B], replay.events.select(&:placed?).map(&:item_id)
    assert_equal 2, replay.events.max_by { |e| e.registration_order || 0 }.registration_order
  end

  def test_good_order_A_C_B_registers_C_directory_before_B_so_B_hits_signed_2
    wo = load_ticket("gsb1109-60178-core.json")
    replay = place_sequence(wo, %w[A C B])

    hits = replay.events.map { |e| [e.item_id, e.hit, e.registration_order] }
    assert_equal [
      ["A", "plan.tar.gz", 1],
      ["C", "plan (1).tar.gz/receipt.txt", 2],
      ["B", "plan (2).tar.gz", 3]
    ], hits

    # C's file implicitly owns the directory candidate plan (1).tar.gz.
    assert_equal({ item_id: "C", role: :directory }, replay.occupancy["plan (1).tar.gz"])
    assert_equal({ item_id: "B", role: :file }, replay.occupancy["plan (2).tar.gz"])

    b_event = replay.events.find { |e| e.item_id == "B" }
    blocker_paths = b_event.blockers.map { |blocker| [blocker[:path], blocker[:item_id], blocker[:role]] }
    assert_includes blocker_paths, ["plan.tar.gz", "A", :file]
    assert_includes blocker_paths, ["plan (1).tar.gz", "C", :directory]
  end

  def test_A_C_B_D_diagnoses_B_signature_conflict_with_D_first_write
    wo = load_ticket
    replay = place_sequence(wo, %w[A C B D])
    d = replay.events.find { |e| e.item_id == "D" }

    assert d.rejected?
    assert_equal "plan (2).tar.gz", d.clash_path
    assert_equal "B", d.clash_occupant
    assert_equal :file, d.clash_role
    assert_equal "ZipKit::PathSet::DirectoryClobbersFile", d.error_class
    assert_equal %w[A C B], replay.events.select(&:placed?).map(&:item_id)
  end

  def test_D_before_B_silently_displaces_B_to_plan_3
    wo = load_ticket
    replay = place_sequence(wo, %w[A C D B])
    b = replay.events.find { |e| e.item_id == "B" }
    d = replay.events.find { |e| e.item_id == "D" }

    assert d.placed?
    assert_equal "plan (2).tar.gz/preview.txt", d.hit
    assert_equal({ item_id: "D", role: :directory }, replay.occupancy["plan (2).tar.gz"])
    assert b.placed?
    assert_equal "plan (3).tar.gz", b.hit
    refute_equal wo.item("B").normalized_signed_path, b.normalized_hit
  end

  def test_snapshot_restore_keeps_failed_attempt_off_registry
    replay = Dispatch::Replay.new
    wo = load_ticket
    snapshot = replay.snapshot

    replay.place(wo.item("A"))
    assert_equal 1, replay.occupancy.size

    # Branch: bad order A then B then failing C.
    replay.place(wo.item("B"))
    replay.place(wo.item("C")) rescue nil
    assert replay.occupancy.key?("plan (1).tar.gz") # B's file remains

    replay.restore(snapshot)
    assert_empty replay.occupancy
    assert_empty replay.events
  end

  def test_literal_one_attachment_in_ACB_state_is_renumbered_via_existing_slot
    wo = Dispatch::WorkOrder.new({
      "ticket" => "E", "cost_mode" => "flat",
      "windows" => [{ "id" => "W", "label" => "w", "cost" => 1, "approval_index" => 0 }],
      "items" => [
        { "id" => "A", "approval_index" => 0, "requested" => "plan.tar.gz", "body" => "a" },
        { "id" => "C", "approval_index" => 1, "requested" => "plan (1).tar.gz/receipt.txt", "body" => "c" },
        { "id" => "B", "approval_index" => 2, "requested" => "plan.tar.gz", "body" => "b" },
        { "id" => "E", "approval_index" => 3, "requested" => "plan (1).tar.gz", "body" => "e" }
      ]
    })
    replay = place_sequence(wo, %w[A C B E])
    e = replay.events.find { |event| event.item_id == "E" }
    assert_equal "plan (3).tar.gz", e.hit
    assert e.renamed
    assert e.hit !~ /\(1\) \(/
  end
end
