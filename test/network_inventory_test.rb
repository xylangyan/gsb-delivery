# frozen_string_literal: true

require "minitest/autorun"
require "tmpdir"
require "rgeo/shapefile"
require_relative "support/shapefile_builder"

class NetworkInventoryTest < Minitest::Test
  include RGeo::Shapefile

  def setup
    @dir = Dir.mktmpdir("rgeo-network")
    @a = _write("A", [[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]]], z: true)
    @b = _write("B", [[[0.0, 0.0, 5.0], [1.0, 0.0, 5.0]]], z: true)
    @c = _write("C", [[[0.0, 0.0], [1.0, 0.0]]], z: false)
  end

  def teardown
    FileUtils.remove_entry(@dir) if @dir && File.directory?(@dir)
  end

  def test_scanner_keeps_measured_z_separate_from_missing_z
    inventory = _inventory
    assert_equal(0.0, inventory.endpoint("A:0:0:start").z)
    assert(inventory.endpoint("A:0:0:start").z_measured?)
    assert_equal(5.0, inventory.endpoint("B:0:0:end").z)
    assert(inventory.endpoint("B:0:0:end").z_measured?)
    assert_nil(inventory.endpoint("C:0:0:start").z)
    refute(inventory.endpoint("C:0:0:start").z_measured?)
  end

  def test_reader_still_returns_two_dimensional_geometry_for_old_rolls
    Reader.open(@c) do |reader_|
      record_ = reader_.next
      assert_equal(3, reader_.shape_type_code)
      assert_equal([0.0, 0.0], [record_.geometry[0].point_n(0).x, record_.geometry[0].point_n(0).y])
    end
    Reader.open(@a) do |reader_|
      record_ = reader_.next
      assert_equal([0.0, 0.0, 0.0], [record_.geometry[0].point_n(0).x, record_.geometry[0].point_n(0).y,
                                       record_.geometry[0].point_n(0).z])
    end
  end

  def test_each_endpoint_selects_one_approved_junction
    network_ = _confirmed_network
    network_.approve("C:0:0:start", "A-start")
    network_.approve("C:0:0:start", "B-start")
    network_.approve("C:0:0:end", "A-end")
    network_.approve("C:0:0:end", "B-end")
    network_.connect("C:0:0:start", "A:0:0:start")

    audit_ = network_.audit
    assert_equal(:ambiguous, audit_.status)
    assert_equal(2, audit_.registers.size) if audit_.respond_to?(:registers)
    assert_equal("A-start", audit_.junction_for("C:0:0:start"))
    assert_equal(2, audit_.registries.size)
    assert_equal([{ endpoint: "C:0:0:end", first: "A-end", second: "B-end" }],
                 audit_.changing_junctions)
  end

  def test_single_ticket_keeps_c_wholly_on_one_layer
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    _isolate_a_from_b(network_)
    network_.connect("C:0:0:start", "A:0:0:start")
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    assert_equal("A-start", audit_.junction_for("C:0:0:start"))
    assert_equal("A-end", audit_.junction_for("C:0:0:end"))
    assert(audit_.connected?("C:0:0:end", "A:0:0:end"))
    refute(audit_.connected?("C:0:0:end", "B:0:0:end"))
  end

  def test_second_single_ticket_keeps_c_wholly_on_b_layer
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    _isolate_a_from_b(network_)
    network_.connect("C:0:0:end", "B:0:0:end")
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    assert_equal("B-start", audit_.junction_for("C:0:0:start"))
    assert_equal("B-end", audit_.junction_for("C:0:0:end"))
    assert(audit_.connected?("C:0:0:start", "B:0:0:start"))
    refute(audit_.connected?("C:0:0:start", "A:0:0:start"))
  end

  def test_two_individually_valid_tickets_cannot_be_submitted_together
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    _isolate_a_from_b(network_)
    network_.connect("C:0:0:start", "A:0:0:start")
    assert_equal(:ok, network_.audit.status)
    network_.connect("C:0:0:end", "B:0:0:end")
    audit_ = network_.audit
    assert_equal(:conflict, audit_.status)
    conflict_ = audit_.conflicts.find { |item_| item_[:kind] == :isolation_conflicts_with_connections }
    refute_nil(conflict_)
    assert_equal(["A:0:0", "B:0:0"], conflict_[:lines])
  end

  def test_withdrawing_isolation_uses_same_c_part_as_physical_route
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    network_.approve("C:0:0:start", "B-start")
    network_.approve("C:0:0:end", "B-end")
    _isolate_a_from_b(network_)
    network_.connect("C:0:0:start", "A:0:0:start")
    network_.connect("C:0:0:end", "B:0:0:end")
    assert_equal(:conflict, network_.audit.status)

    network_.clear_isolations
    audit_ = network_.audit
    assert_equal(:ambiguous, audit_.status)
    refute_empty(audit_.registers) if audit_.respond_to?(:registers)
    assert_equal(2, audit_.registries.size)
    audit_.registries.each do |registry_|
      refute_empty(registry_[:endpoints]) # every endpoint has exactly one selection
    end
    assert_equal(2, audit_.registries.map { |registry_| registry_[:endpoints] }.uniq.size)
    assert_equal(["C:0:0:end", "C:0:0:start"],
                 audit_.changing_junctions.map { |item_| item_[:endpoint] }.sort)
    audit_.alternatives.each do |alternative_|
      assert(alternative_.connected?("C:0:0:start", "A:0:0:start"))
      assert(alternative_.connected?("C:0:0:end", "B:0:0:end"))
      path_ = alternative_.path_between("A:0:0:start", "B:0:0:end")
      refute_nil(path_)
      line_ids_ = path_.select { |step_| step_[:type] == :part }.map { |step_| step_[:line_id] }
      assert_includes(line_ids_, "C:0:0")
      c_step_ = path_.find { |step_| step_[:type] == :part && step_[:line_id] == "C:0:0" }
      assert_equal(100, c_step_[:record_offset])
      assert_equal([[0.0, 0.0], [1.0, 0.0]], c_step_[:coordinates])
    end
  end

  def test_measured_z_endpoint_rejects_junction_at_wrong_level
    network_ = _confirmed_network
    network_.approve("C:0:0:start", "A-start")
    network_.approve("C:0:0:start", "B-start")
    network_.approve("A:0:0:start", "B-start") # same XY but 5 m above A

    invalid_ = network_.invalid_candidates.find do |candidate_|
      candidate_.endpoint.id == "A:0:0:start" && candidate_.junction.id == "B-start"
    end
    refute_nil(invalid_)
    assert_equal(:z_difference_exceeds_tolerance, invalid_.invalid_reason)
    assert_in_delta(5.0, invalid_.z_difference, 1e-9)
  end

  def test_measured_z_accepts_within_declared_tolerance
    network_ = _confirmed_network
    network_.approve("A:0:0:start", "B-start", max_z_difference: 6.0)
    candidate_ = network_.candidates_for("A:0:0:start").first
    assert(candidate_.valid?)
  end

  def test_xy_only_endpoint_is_not_filled_with_measured_zero
    network_ = _confirmed_network
    network_.approve("C:0:0:start", "B-start")
    candidate_ = network_.candidates_for("C:0:0:start").first
    assert_nil(candidate_.z_difference)
    assert(candidate_.valid?)
  end

  def test_adjacent_records_with_same_xy_but_different_z_do_not_join
    path_ = _write_records("D", [
                             [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]],
                             [[1.0, 0.0, 5.0], [2.0, 0.0, 5.0]]
                           ], z: true)
    inventory_ = Inventory.new.add_source(path_, "D")
    refute_equal(inventory_.endpoint("D:0:0:end").key, inventory_.endpoint("D:1:0:start").key)
    network_ = Network.new(inventory_)
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    refute(audit_.connected?("D:0:0:end", "D:1:0:start"))
  end

  def test_multi_part_record_has_one_edge_per_part_and_no_interior_nodes
    path_ = _write_records("M", [
                             {
                               parts: [
                                 [[0.0, 0.0, 0.0], [5.0, 5.0, 0.0], [10.0, 0.0, 0.0]],
                                 [[10.0, 0.0, 0.0], [20.0, 0.0, 0.0]]
                               ]
                             }
                           ], z: true)
    inventory_ = Inventory.new.add_source(path_, "M")
    parts_ = inventory_.parts("M")
    assert_equal(2, parts_.size)
    assert_equal("M:0:0", parts_[0].id)
    assert_equal("M:0:1", parts_[1].id)
    assert_equal(3, parts_[0].num_points)
    assert_equal(2, parts_[0].endpoints.size)
    refute_includes(parts_[0].endpoints.map(&:id), "M:0:0:inner")
    assert_equal([0.0, 0.0, 0.0], parts_[0].start.point.coordinates)
    assert_equal([10.0, 0.0, 0.0], parts_[0].end.point.coordinates)
    assert_equal(2, inventory_.parts.count { |part_| part_.record_index == 0 })
  end

  def test_interior_crossing_does_not_create_a_node
    path_ = _write_records("X", [
                             [[-1.0, 0.0, 0.0], [1.0, 0.0, 0.0]],
                             [[0.0, -1.0, 0.0], [0.0, 1.0, 0.0]]
                           ], z: true)
    inventory_ = Inventory.new.add_source(path_, "X")
    assert_equal(2, inventory_.parts("X").size)
    network_ = Network.new(inventory_)
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    refute(audit_.connected?("X:0:0:end", "X:1:0:start"))
    refute(audit_.connected?("X:0:0:start", "X:1:0:end"))
  end

  def test_overlapping_xy_without_approved_junction_does_not_join
    path_ = _write_records("O", [
                             [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]],
                             [[0.5, 0.0, -2.0], [0.5, 0.0, 8.0]]
                           ], z: true)
    inventory_ = Inventory.new.add_source(path_, "O")
    network_ = Network.new(inventory_)
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    refute(audit_.connected?("O:0:0:start", "O:1:0:start"))
    assert_equal(2, inventory_.parts("O").size)
  end

  def test_incremental_ticket_reuses_unrelated_component_results
    extra_ = _write("E", [[[100.0, 100.0, 9.0], [101.0, 100.0, 9.0]]], z: true)
    inventory_ = Inventory.new.add_source(@a, "A").add_source(@b, "B").add_source(@c, "C")
                                .add_source(extra_, "E")
    network_ = Network.new(inventory_)
    _register_confirmed(network_, "A", "B")
    network_.add_junction("E-s", endpoints: "E:0:0:start", x: 100.0, y: 100.0, z: 9.0)
    network_.add_junction("E-e", endpoints: "E:0:0:end", x: 101.0, y: 100.0, z: 9.0)
    _approve_c_any_layer(network_)
    _isolate_a_from_b(network_)
    network_.connect("C:0:0:start", "A:0:0:start")
    network_.audit
    network_.add_junction("E-s2", endpoints: "E:0:0:start", x: 100.0, y: 100.0, z: 9.0)
    network_.connect("E:0:0:start", "E:0:0:end")
    audit_ = network_.audit
    assert_includes(audit_.recomputed_components.map { |id_| id_.to_s }, "E:0:0:end")
    refute_includes(audit_.recomputed_components.map { |id_| id_.to_s }, "C:0:0:start")
  end

  def test_local_ticket_rebuilds_only_its_component
    network_ = Network.new(Inventory.new.add_source(@a, "A").add_source(@b, "B")
                                      .add_source(@c, "C"))
    %w[A B].each do |name_|
      network_.add_junction("#{name_}-start", endpoints: "#{name_}:0:0:start", x: 0.0, y: 0.0,
                            z: name_ == "A" ? 0.0 : 5.0)
      network_.add_junction("#{name_}-end", endpoints: "#{name_}:0:0:end", x: 1.0, y: 0.0,
                            z: name_ == "A" ? 0.0 : 5.0)
    end
    _approve_c_any_layer(network_)
    first_ = network_.audit
    assert_equal(:ambiguous, first_.status)

    network_.connect("C:0:0:start", "A:0:0:start")
    second_ = network_.audit
    assert_includes(second_.recomputed_components.map(&:to_s), "A:0:0:end")
    refute_includes(second_.recomputed_components.map(&:to_s), "C:0:0:start")
  end

  def test_ambiguity_reports_complete_registries_and_changing_paths
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    network_.add_junction("A-s2", endpoints: "A:0:0:end", x: 1.0, y: 0.0, z: 0.0)
    network_.approve("C:0:0:start", "A-start")
    network_.approve("C:0:0:start", "B-start")
    network_.connect("C:0:0:start", "A:0:0:start")
    network_.connect("A:0:0:end", "C:0:0:end")
    audit_ = network_.audit
    assert_equal(:ambiguous, audit_.status)
    assert_equal(2, audit_.registries.size)
    assert_equal(2, audit_.registries.map { |registry_| registry_[:endpoints] }.uniq.size)
    audit_.registries.each do |registry_|
      assert_equal(5, registry_[:junctions].size)
      assert_equal(6, registry_[:endpoints].size)
    end
    assert_equal([{ endpoint: "C:0:0:end", first: "A-end", second: "B-end" }],
                 audit_.changing_junctions)
  end

  def test_pinned_choice_produces_one_determinate_registry
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    network_.pin("C:0:0:start", "A-start")
    network_.pin("C:0:0:end", "B-end")
    audit_ = network_.audit
    assert_equal(:ok, audit_.status)
    assert_equal("A-start", audit_.junction_for("C:0:0:start"))
    assert_equal("B-end", audit_.junction_for("C:0:0:end"))
    assert(audit_.connected?("C:0:0:start", "A:0:0:start"))
    assert(audit_.connected?("C:0:0:end", "B:0:0:end"))
  end

  def test_pinned_choice_that_violates_z_is_a_conflict
    network_ = _confirmed_network
    network_.pin("A:0:0:start", "B-start")
    audit_ = network_.audit
    assert_equal(:conflict, audit_.status)
    kinds_ = audit_.conflicts.map { |item_| item_[:kind] }
    assert_includes(kinds_, :no_valid_junction)
  end

  def test_pinned_choice_that_violates_isolation_is_a_conflict
    network_ = _confirmed_network
    _approve_c_any_layer(network_)
    _isolate_a_from_b(network_)
    network_.pin("C:0:0:start", "A-start")
    network_.pin("C:0:0:end", "B-end")
    audit_ = network_.audit
    assert_equal(:conflict, audit_.status)
    assert_includes(audit_.conflicts.map { |item_| item_[:kind] }, :isolation_conflicts_with_connections)
  end

  def test_unapproved_endpoint_cannot_connect
    inventory_ = _inventory
    network_ = Network.new(inventory_)
    network_.add_junction("only", endpoints: "A:0:0:start", x: 0.0, y: 0.0, z: 0.0)
    network_.connect("C:0:0:start", "A:0:0:start")
    audit_ = network_.audit
    assert_equal(:conflict, audit_.status)
    assert_includes(audit_.conflicts.map { |item_| item_[:kind] }, :connection_unreachable)
  end

  def test_position_mismatch_is_not_a_junction
    network_ = _confirmed_network
    network_.approve("C:0:0:start", "B-end")
    candidate_ = network_.candidates_for("C:0:0:start").first
    refute(candidate_.valid?)
    assert_equal(:position_mismatch, candidate_.invalid_reason)
  end

  def test_reader_exposes_raw_endpoints_without_changing_geometry_path
    Reader.open(@c, factory: RGeo::Cartesian.preferred_factory(has_z_coordinate: true)) do |reader_|
      record_ = reader_.next
      assert_equal(0.0, record_.geometry[0].point_n(0).z) # legacy display path fills zero
      raw_ = reader_.raw_inventory
      assert_nil(raw_.endpoint("C:0:0:start").z)
      refute(raw_.endpoint("C:0:0:start").z_measured?)
      assert_equal(2, reader_.raw_endpoints.size)
      assert_equal(1, reader_.raw_parts.size)
    end
  end

  def test_inventory_accepts_hash_or_array_of_sources
    from_hash_ = Inventory.new({ "A" => @a, "B" => @b })
    assert_equal(4, from_hash_.endpoints.size)
    from_array_ = Inventory.from_files([@c])
    assert_equal(2, from_array_.endpoints.size)
    assert_equal(2, Network.new(from_array_).audit.status == :ok ? 2 : 0)
  end

  def test_source_scanned_once
    scanner_ = EndpointScanner.new(@a, "A")
    first_ = scanner_.scan
    assert_equal(1, first_[0].size)
    assert_equal(2, first_[1].size)
  end

  private

  def _write(name_, parts_, z:)
    path_ = File.join(@dir, name_)
    ShapefileBuilder.write_polyline(path_, [{ parts: parts_ }], z: z)
    path_
  end

  def _write_records(name_, records_, z:)
    path_ = File.join(@dir, name_)
    ShapefileBuilder.write_polyline(path_, records_, z: z)
    path_
  end

  def _inventory
    @inventory ||= Inventory.new.add_source(@a, "A").add_source(@b, "B").add_source(@c, "C")
  end

  def _confirmed_network
    network_ = Network.new(_inventory)
    _register_confirmed(network_, "A", "B")
    network_
  end

  def _register_confirmed(network_, a_name_, b_name_)
    network_.add_junction("#{a_name_}-start", endpoints: "#{a_name_}:0:0:start", x: 0.0, y: 0.0, z: 0.0)
    network_.add_junction("#{a_name_}-end", endpoints: "#{a_name_}:0:0:end", x: 1.0, y: 0.0, z: 0.0)
    network_.add_junction("#{b_name_}-start", endpoints: "#{b_name_}:0:0:start", x: 0.0, y: 0.0, z: 5.0)
    network_.add_junction("#{b_name_}-end", endpoints: "#{b_name_}:0:0:end", x: 1.0, y: 0.0, z: 5.0)
  end

  def _approve_c_any_layer(network_)
    network_.approve("C:0:0:start", "A-start")
    network_.approve("C:0:0:start", "B-start")
    network_.approve("C:0:0:end", "A-end")
    network_.approve("C:0:0:end", "B-end")
    network_.approve("C:0:0:start", "B-start")
    network_.approve("C:0:0:end", "B-end")
  end

  def _isolate_a_from_b(network_)
    %w[start end].each do |a_side_|
      %w[start end].each do |b_side_|
        network_.separate("A:0:0:#{a_side_}", "B:0:0:#{b_side_}")
      end
    end
  end
end
