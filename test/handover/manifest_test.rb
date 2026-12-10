# frozen_string_literal: true

require_relative 'helper'

class ManifestTest < Minitest::Test
  include HandoverFixture

  def test_loads_declared_tables_and_windows
    assert_equal 'sorting-library-2026-12', manifest.handover_id
    assert_equal Date.new(2026, 12, 14), manifest.final_night
    assert_equal Date.new(2026, 12, 21), manifest.retirement_not_before
    assert_equal %w[inventory_items stock_notes].sort, manifest.table_names.sort
    assert_equal 3, manifest.windows.size
  end

  def test_window_capacity_is_the_smaller_of_slots_and_sign_off
    window = manifest.window_for('2026-12-14')
    assert_equal 1, window.capacity
  end

  def test_rejects_unknown_action
    data = YAML.safe_load(File.read(HandoverFixture::MANIFEST), permitted_classes: [Date], aliases: true)
    data['windows'].first['authorizations'].first['actions'] = ['approve']
    error = assert_raises(Ridgepole::Handover::ManifestError) do
      Ridgepole::Handover::Manifest.new(data)
    end
    assert_match(/unknown actions/, error.message)
  end

  def test_rejects_final_night_without_window
    data = YAML.safe_load(File.read(HandoverFixture::MANIFEST), permitted_classes: [Date], aliases: true)
    data['final_night'] = '2026-12-99'
    assert_raises(Ridgepole::Handover::ManifestError) do
      Ridgepole::Handover::Manifest.new(data)
    end
  end

  def test_rejects_retirement_before_final_night
    data = YAML.safe_load(File.read(HandoverFixture::MANIFEST), permitted_classes: [Date], aliases: true)
    data['retirement']['not_before'] = '2026-12-01'
    assert_raises(Ridgepole::Handover::ManifestError) do
      Ridgepole::Handover::Manifest.new(data)
    end
  end

  def test_digest_is_stable
    first = manifest.digest
    second = Ridgepole::Handover::Manifest.load(HandoverFixture::MANIFEST).digest
    assert_equal first, second
    assert_equal 64, first.length
  end
end
