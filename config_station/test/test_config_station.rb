# frozen_string_literal: true

require "test/unit"
require_relative "../lib/config_station"

class TestConfigStation < Test::Unit::TestCase
  NORTH = %w[cabinets north limit].freeze
  WEST = %w[cabinets west limit].freeze
  SOUTH = %w[cabinets south limit].freeze
  OLD_SHIFT = %w[cabinets old_shift limit].freeze
  NORTH_CONSTRAINTS = %w[cabinets north constraints].freeze
  WEST_CONSTRAINTS = %w[cabinets west constraints].freeze

  # Site A: north and west already share one limit through an alias;
  # a read-only constraints mapping is shared the same way.
  SITE_A = <<~YAML
    constraints: &shared_constraints
      region: north
      review: weekly
    cabinets:
      north:
        limit: &shared_limit
          max: 100
          min: 10
        constraints: *shared_constraints
      west:
        limit: *shared_limit
        constraints: *shared_constraints
      south:
        limit:
          max: 40
          min: 5
        constraints:
          region: south
          review: daily
      old_shift:
        limit:
          max: 20
          min: 2
  YAML

  # Site B: a different installed volume.  North inherits values
  # through a merge key while west holds an independent copy, so the
  # two cabinets have diverged.
  SITE_B = <<~YAML
    defaults: &defaults
      min: 10
    cabinets:
      north:
        limit:
          <<: *defaults
          max: 100
      west:
        limit:
          max: 100
          min: 10
      south:
        limit:
          max: 60
          min: 6
      old_shift:
        limit:
          max: 25
          min: 3
  YAML

  # Site C: the old inspection shift aliases the very same limit as
  # north and west, so correcting the shared object in place would
  # also rewrite a cabinet the sign-off does not authorize.
  SITE_C = <<~YAML
    cabinets:
      north:
        limit: &shared_limit
          max: 100
          min: 10
      west:
        limit: *shared_limit
      old_shift:
        limit: *shared_limit
      south:
        limit:
          max: 40
          min: 5
  YAML

  NEW_LIMIT = { "max" => 120, "min" => 12 }.freeze

  def build_station(second_yaml: SITE_B)
    station = ConfigStation::Station.new
    station.add_site(ConfigStation::Site.new("site-a", SITE_A))
    station.add_site(ConfigStation::Site.new("site-b", second_yaml))
    station
  end

  def sign_off(version: 1, releases: { "site-a" => 101, "site-b" => 55 },
               locations: [NORTH, WEST], content: NEW_LIMIT)
    ConfigStation::SignOff.new(version: version, releases: releases,
                               items: [{ locations: locations, content: content }])
  end

  def test_publish_shares_one_limit_between_north_and_west
    station = build_station
    result = station.publish(sign_off)

    assert_true result.effective?
    station.sites.each_value do |site|
      assert_true site.shared?(NORTH, WEST), "site #{site.id} must keep north and west on one limit"
      assert_equal NEW_LIMIT, site.query(NORTH)
      assert_equal NEW_LIMIT, site.query(WEST)
    end
  end

  def test_signed_old_values_stay_on_unauthorized_cabinets
    station = build_station
    station.publish(sign_off)

    site_a = station.site("site-a")
    assert_equal({ "max" => 40, "min" => 5 }, site_a.query(SOUTH))
    assert_equal({ "max" => 20, "min" => 2 }, site_a.query(OLD_SHIFT))

    site_b = station.site("site-b")
    assert_equal({ "max" => 60, "min" => 6 }, site_b.query(SOUTH))
    assert_equal({ "max" => 25, "min" => 3 }, site_b.query(OLD_SHIFT))
  end

  def test_diverged_site_is_reunited_on_one_source
    station = build_station
    site_b = station.site("site-b")
    assert_false site_b.shared?(NORTH, WEST), "fixture: site-b starts diverged"

    result = station.publish(sign_off)

    assert_true site_b.shared?(NORTH, WEST)
    assert_equal :rebind, result.plans["site-b"].strategy
    assert_equal [NORTH, WEST], result.plans["site-b"].touched
  end

  def test_publish_touches_fewest_authorized_locations
    station = build_station
    result = station.publish(sign_off)

    # Site A already shares one limit, so correcting the shared
    # object in place touches only the anchor position.
    plan_a = result.plans["site-a"]
    assert_equal :minimal, plan_a.strategy
    assert_equal 1, plan_a.touched_count
    assert_equal [NORTH], plan_a.touched

    # The published volume keeps west reading from the same source.
    assert_match(/&/, station.site("site-a").volume_yaml)
    assert_match(/\*/, station.site("site-a").volume_yaml)
  end

  def test_in_place_correction_rejected_when_old_shift_shares_the_anchor
    station = build_station(second_yaml: SITE_C)
    result = station.publish(sign_off)

    site_c = station.site("site-b")
    plan = result.plans["site-b"]
    assert_equal :rebind, plan.strategy
    assert_equal 2, plan.touched_count

    assert_true site_c.shared?(NORTH, WEST)
    assert_equal NEW_LIMIT, site_c.query(NORTH)
    # The old shift keeps its previously signed value.
    assert_equal({ "max" => 100, "min" => 10 }, site_c.query(OLD_SHIFT))
    assert_false site_c.shared?(NORTH, OLD_SHIFT)
  end

  def test_blocked_site_keeps_old_version_and_round_is_not_effective
    station = build_station
    station.publish(sign_off(version: 1))
    station.site("site-b").offline!

    result = station.publish(sign_off(version: 2))

    assert_false result.effective?, "a half update must not show as officially effective"
    assert_equal ["site-b"], result.blocked.keys
    assert_equal 1, result.blocked["site-b"].version_in_use
    assert_equal :unreachable, result.blocked["site-b"].reason

    assert_equal 2, station.site("site-a").version
    assert_equal 1, station.site("site-b").version
    assert_equal 1, station.current_version
    assert_equal [2], station.pending_versions
    assert_equal 1, result.status[:current_version]
    assert_equal({ version_in_use: 1, reason: :unreachable }, result.status[:blocked]["site-b"])
  end

  def test_unloadable_correction_is_reported_with_the_blocked_site
    station = build_station
    station.publish(sign_off(version: 1))
    missing = %w[cabinets east limit]
    result = station.publish(sign_off(version: 2, locations: [NORTH, missing]))

    assert_false result.effective?
    assert_equal %w[site-a site-b], result.blocked.keys.sort
    result.blocked.each_value do |site|
      assert_equal :cannot_load, site.reason
      assert_equal 1, site.version_in_use
    end
    assert_equal 1, station.current_version
  end

  def test_crossed_corrections_highest_version_confirmed_by_both_is_current
    station = build_station
    station.publish(sign_off(version: 2))
    assert_equal 2, station.current_version

    # Version 3 reaches only site A; site B never connects.
    station.site("site-b").offline!
    station.publish(sign_off(version: 3, content: { "max" => 130, "min" => 13 }))
    assert_equal 2, station.current_version
    assert_equal [3], station.pending_versions
    assert_equal 3, station.site("site-a").version
    assert_equal 2, station.site("site-b").version

    # Site B reconnects and confirms; version 3 becomes current.
    station.site("site-b").online!
    result = station.publish(sign_off(version: 3, content: { "max" => 130, "min" => 13 }))
    assert_true result.effective?
    assert_equal 3, station.current_version
    assert_equal [], station.pending_versions
    assert_false result.receipts["site-a"].applied?, "site A already ran version 3"
    assert_true result.receipts["site-b"].applied?
  end

  def test_late_arrival_of_a_superseded_correction_does_not_regress
    station = build_station
    station.publish(sign_off(version: 2))
    station.publish(sign_off(version: 3, content: { "max" => 130, "min" => 13 }))

    result = station.publish(sign_off(version: 2))

    assert_true result.effective?
    station.sites.each_value do |site|
      assert_equal 3, site.version
      assert_equal({ "max" => 130, "min" => 13 }, site.query(NORTH))
      assert_true site.confirmed?(2)
    end
    assert_equal 3, station.current_version
  end

  def test_receipts_verify_values_sharing_and_release_version
    station = build_station
    result = station.publish(sign_off(version: 2))

    result.receipts.each do |site_id, receipt|
      assert_equal site_id, receipt.site_id
      assert_equal 2, receipt.version
      assert_equal({ "max" => 120, "min" => 12 }, receipt.cabinet_values.dig("north", "limit"))
      assert_equal({ "max" => 120, "min" => 12 }, receipt.cabinet_values.dig("west", "limit"))
      assert_equal true, receipt.sharing[[NORTH, WEST]]
      assert_true receipt.applied?
    end
    # The sign-off carries each site's own release version.
    assert_equal 101, result.receipts["site-a"].release
    assert_equal 55, result.receipts["site-b"].release
  end

  def test_old_published_versions_reopen_as_they_were
    station = build_station
    station.publish(sign_off(version: 1))
    station.publish(sign_off(version: 2, content: { "max" => 130, "min" => 13 }))

    site_a = station.site("site-a")
    assert_equal({ "max" => 100, "min" => 10 }, ConfigStation::PlainData.fetch_path(site_a.reopen(0), NORTH))
    assert_equal({ "max" => 120, "min" => 12 }, ConfigStation::PlainData.fetch_path(site_a.reopen(1), NORTH))
    assert_equal({ "max" => 130, "min" => 13 }, ConfigStation::PlainData.fetch_path(site_a.reopen(2), NORTH))
    assert_raise(KeyError) { site_a.reopen(99) }
  end

  def test_frozen_shared_config_stays_queryable_in_real_runs
    station = build_station
    station.publish(sign_off)

    site_a = station.site("site-a")
    assert_true site_a.config.frozen?
    assert_true site_a.query(NORTH).frozen?
    assert_same site_a.query(NORTH), site_a.query(WEST)
    assert_raise(FrozenError) { site_a.query(NORTH)["max"] = 1 }

    # The still-shared read-only lower-level config is queryable too.
    assert_true site_a.shared?(NORTH_CONSTRAINTS, WEST_CONSTRAINTS)
    assert_true site_a.query(NORTH_CONSTRAINTS).frozen?
    assert_equal "north", site_a.query(NORTH_CONSTRAINTS)["region"]
  end

  def test_sign_off_lists_authorized_locations_and_releases
    so = sign_off

    assert_equal [[NORTH, WEST]], so.items.map(&:locations)
    assert_equal NEW_LIMIT, so.items.first.content
    assert_true so.authorized?(NORTH)
    assert_true so.authorized?(WEST)
    assert_false so.authorized?(SOUTH)
    assert_equal [NORTH, WEST], so.authorized_locations
    assert_equal 101, so.release_for("site-a")
    assert_equal 55, so.release_for("site-b")
    assert_raise(KeyError) { so.release_for("site-x") }
  end

  def test_sign_off_requires_locations_and_plain_content
    assert_raise(ArgumentError) do
      ConfigStation::SignOff.new(version: 1, releases: {}, items: [{ locations: [], content: {} }])
    end
    assert_raise(ArgumentError) do
      ConfigStation::SignOff.new(version: 1, releases: {}, items: [{ locations: [NORTH], content: Object.new }])
    end
  end

  def test_publish_requires_a_release_version_for_every_site
    station = build_station
    assert_raise(ArgumentError) do
      station.publish(sign_off(releases: { "site-a" => 101 }))
    end
  end

  def test_volume_accepts_only_plain_yaml_and_honors_aliases_and_merge_keys
    data = ConfigStation::Volume.load(SITE_B)
    assert_equal({ "min" => 10, "max" => 100 }, ConfigStation::PlainData.fetch_path(data, NORTH))

    aliased = ConfigStation::Volume.load(SITE_A)
    assert_true ConfigStation::Volume.shared?(aliased, NORTH, WEST)

    assert_raise(ConfigStation::VolumeError) do
      ConfigStation::Volume.load("--- !ruby/object:Object {}\n")
    end
    assert_raise(ConfigStation::VolumeError) do
      ConfigStation::Volume.load("---\n:a: 1\n")
    end
  end

  def test_equal_value_copies_count_as_diverged
    diverged = ConfigStation::Volume.load(SITE_B)
    assert_false ConfigStation::Volume.shared?(diverged, NORTH, WEST)
    assert_equal ConfigStation::PlainData.fetch_path(diverged, NORTH),
                 ConfigStation::PlainData.fetch_path(diverged, WEST)

    shared = ConfigStation::Volume.load(SITE_A)
    assert_true ConfigStation::Volume.shared?(shared, NORTH, WEST)
  end
end
