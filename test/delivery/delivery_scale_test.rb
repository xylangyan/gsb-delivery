# frozen_string_literal: true

require "minitest/autorun"
require "json"
require "tmpdir"
require_relative "../../lib/rgeo-geojson"

class DeliveryScaleTest < Minitest::Test # :nodoc:
  Delivery = RGeo::GeoJSON::Delivery

  def setup
    @coder = RGeo::GeoJSON::Coder.new(
      geo_factory: RGeo::Cartesian.simple_factory(
        has_z_coordinate: true,
        has_m_coordinate: true
      )
    )
  end

  def test_hundred_thousand_short_lines_agree_end_to_end
    Dir.mktmpdir do |dir|
      volume = File.join(dir, "volume.json")
      table = File.join(dir, "observations.json")
      count = 100_000
      write_volume(volume, count)
      write_table(table, count)

      manifest = {
        "source" => "S1",
        "capacity" => count * 2,
        "permitted_fields" => %w[source direction grade],
        "shareable_sections" => [],
      }

      report = Delivery::Publisher.new(@coder).verify_file(
        volume, table: table, manifest: manifest, collect: true
      )
      mileage = Delivery::MileageTerminal.new(manifest).rows(table)

      assert_equal count, report.records
      assert_equal count * 2, report.observations
      assert_equal count, report.members
      assert_equal mileage, report.rows.map { |row| row.values_at("record_id", "member_index", "vertex_index", "meters") }
    end
  end

  def test_collinear_and_same_coordinate_records_survive_big_volume
    Dir.mktmpdir do |dir|
      volume = File.join(dir, "volume.json")
      count = 10_000
      features = Array.new(count) do |i|
        x = i / 2
        y = i.odd? ? 0 : 1
        {
          "type" => "Feature",
          "id" => "r#{i}",
          "geometry" => {
            "type" => "LineString",
            "coordinates" => [[x, y], [x, y + 1]],
          },
          "properties" => { "source" => "S1", "direction" => "forward", "grade" => "G" },
        }
      end
      File.write(volume, JSON.generate("type" => "FeatureCollection", "features" => features))

      rows = Delivery::ElevationTerminal.new.members(volume).to_a
      assert_equal count, rows.size
      assert_equal features.map { |feature| feature["id"] }.sort, rows.map { |row| row["record_id"] }.sort
    end
  end

  private

  def write_volume(path, count)
    File.open(path, "wb") do |io|
      io.write('{"type":"FeatureCollection","features":[')
      count.times do |i|
        x = i * 2
        feature = {
          "type" => "Feature",
          "id" => "r#{i}",
          "geometry" => {
            "type" => "LineString",
            "coordinates" => [[x, 0, 1, i], [x + 1, 1, 2, i + 1]],
          },
          "properties" => {
            "source" => "S1",
            "direction" => "forward",
            "grade" => "G#{i % 3}",
          },
        }
        io.write(",") unless i.zero?
        io.write(JSON.generate(feature))
        io.flush if (i % 1000).zero?
      end
      io.write("]}")
    end
  end

  def write_table(path, count)
    File.open(path, "wb") do |io|
      io.write('{"observations":[')
      count.times do |i|
        rows = [
          { "record_id" => "r#{i}", "source" => "S1", "direction" => "forward",
            "member_index" => 0, "vertex_index" => 0, "meters" => i.to_f },
          { "record_id" => "r#{i}", "source" => "S1", "direction" => "forward",
            "member_index" => 0, "vertex_index" => 1, "meters" => i + 1.0 },
        ]
        rows.each_with_index do |row, j|
          io.write(",") if i > 0 || j > 0
          io.write(JSON.generate(row))
        end
        io.flush if (i % 1000).zero?
      end
      io.write("]}")
    end
  end
end
