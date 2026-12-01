# frozen_string_literal: true

require "minitest/autorun"
require "rgeo/shapefile"
require "tmpdir"
require "fileutils"
require_relative "measure_evidence/shape_writer"

class MeasureEvidenceTest < Minitest::Test
  INVALID_M = MeasureShapeWriter::INVALID_M

  def setup
    @tmpdir = Dir.mktmpdir("gsb-measure-evidence-")
  end

  def teardown
    FileUtils.remove_entry(@tmpdir) if @tmpdir && Dir.exist?(@tmpdir)
  end

  def test_fold_back_queries_same_point_but_different_segments
    path = write_foldback_archive("foldback")

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      assert_equal(1, archive.num_records)

      hits_at_5 = archive.locate(5.0)
      hits_at_15 = archive.locate(15.0)

      assert_equal(1, hits_at_5.size)
      assert_equal(1, hits_at_15.size)

      # A unique result also behaves like the single location.
      assert_equal(0, hits_at_5.segment_index)
      assert_equal(1, hits_at_15.segment_index)
      assert_equal(0, hits_at_5[:record_index])
      assert_equal(5.0, hits_at_5[:x])
      assert_equal("POINT (5.0 0.0)", hits_at_5.point.as_text)
      assert_respond_to(hits_at_5, :each)

      hit_5 = hits_at_5.first
      hit_15 = hits_at_15.first

      assert_equal([0, 0, 0], [hit_5.record_index, hit_5.part_index, hit_5.segment_index])
      assert_equal([0, 0, 1], [hit_15.record_index, hit_15.part_index, hit_15.segment_index])

      assert_in_delta(5.0, hit_5.x, 1e-12)
      assert_in_delta(0.0, hit_5.y, 1e-12)
      assert_in_delta(5.0, hit_15.x, 1e-12)
      assert_in_delta(0.0, hit_15.y, 1e-12)
      assert_in_delta(0.5, hit_5.fraction, 1e-12)
      assert_in_delta(0.5, hit_15.fraction, 1e-12)

      assert_equal("POINT (5.0 0.0)", hit_5.point.as_text)
      assert_equal("POINT (5.0 0.0)", hit_15.point.as_text)

      assert_equal(0.0, hit_5.before.m)
      assert_equal([0.0, 0.0], [hit_5.before.x, hit_5.before.y])
      assert_equal(10.0, hit_5.after.m)
      assert_equal([10.0, 0.0], [hit_5.after.x, hit_5.after.y])
      assert_equal(0, hit_5.before.vertex_index)
      assert_equal(1, hit_5.after.vertex_index)

      assert_equal(10.0, hit_15.before.m)
      assert_equal([10.0, 0.0], [hit_15.before.x, hit_15.before.y])
      assert_equal(20.0, hit_15.after.m)
      assert_equal([0.0, 0.0], [hit_15.after.x, hit_15.after.y])
      assert_equal(1, hit_15.before.vertex_index)
      assert_equal(2, hit_15.after.vertex_index)

      provenance_5 = [hit_5.record_index, hit_5.part_index, hit_5.segment_index]
      provenance_15 = [hit_15.record_index, hit_15.part_index, hit_15.segment_index]
      refute_equal(provenance_5, provenance_15)

      assert_equal(hit_5.segment, archive.segments[0])
      assert_equal(hit_15.segment, archive.segments[1])

      first_match = archive.find(5.0)
      assert_equal(hit_5.segment_index, first_match.segment_index)
    end
  end

  def test_reader_hook_and_two_dimensional_factory_still_read_as_before
    path = write_foldback_archive("foldback-2d")
    two_d_factory = RGeo::Cartesian.simple_factory

    RGeo::Shapefile::Reader.open(path, factory: two_d_factory) do |file|
      record = file.next
      geometry = record.geometry

      assert_equal("MultiLineString", geometry.geometry_type.name.split("::").last)
      line = geometry.geometry_n(0)
      assert_equal(3, line.num_points)
      assert_equal(0.0, line.point_n(0).x)
      assert_equal(10.0, line.point_n(1).x)
      assert_equal(0.0, line.point_n(2).x)
      assert_nil(line.point_n(1).m)

      hits_5 = file.measure_query(5.0)
      hits_15 = file.locate_measure(15.0)
      assert_equal(0, hits_5.first.segment_index)
      assert_equal(1, hits_15.first.segment_index)
      assert_equal(5.0, file.measure_index.locate(5.0).first.x)

      evidence_record = file.measure_evidence.record_at(0)
      assert_equal(3, evidence_record.vertices.size)
      assert_equal([0.0, 10.0, 20.0], evidence_record.vertices.map(&:m))
    end
  end

  def test_legacy_reader_still_zeroes_invalid_m_but_evidence_keeps_flag
    path = write_invalid_middle_archive("invalid-middle")

    RGeo::Shapefile::Reader.open(path) do |file|
      line = file.next.geometry.geometry_n(0)
      assert_equal(0.0, line.point_n(1).m)
    end

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      record = archive.record_at(0)
      middle = record.vertices[1]

      assert(record.m_section_present?)
      assert(middle.invalid_m?)
      assert_equal(INVALID_M, middle.m)
      refute_equal(0.0, middle.m)
      assert_equal([0, 0, 1], [middle.record_index, middle.part_index, middle.index])

      invalid_vertices = archive.invalid_m_vertices
      assert_equal(1, invalid_vertices.size)
      assert_equal(1, invalid_vertices.first.index)
      assert_equal(INVALID_M, invalid_vertices.first.m)

      assert(archive.issues.any? do |issue|
        issue.code == :invalid_m_value && issue.vertex_index == 1 && issue.part_index == 0
      end)
      assert(record.issues.any? { |issue| issue.code == :invalid_m_value })

      assert_equal([], archive.locate(5.0))
      assert_nil(archive.find(5.0))

      valid_edges = record.segments.map(&:status)
      assert_equal([:invalid_m, :invalid_m], valid_edges)
    end
  end

  def test_polyline_z_without_m_section_is_missing_array_not_zero
    path = write_z_only_archive("z-only")

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      record = archive.record_at(0)

      assert_equal(13, record.shape_type_code)
      assert(record.z_section_present?)
      assert_equal([100.0, 101.0, 102.0], record.vertices.map(&:z))

      refute(record.m_section_present?)
      assert_equal([record], archive.missing_m_array_records)
      assert(archive.issues.any? { |issue| issue.code == :missing_m_array && issue.record_index == 0 })

      record.vertices.each do |vertex|
        assert_nil(vertex.m)
        refute(vertex.m_present?)
        refute(vertex.m_valid?)
        refute(vertex.invalid_m?)
      end

      assert_equal([], archive.locate(5.0))
      assert_equal([], archive.query(0.0))
    end

    RGeo::Shapefile::Reader.open(path) do |file|
      record = file.next
      refute_nil(record.geometry)
      line = record.geometry.geometry_n(0)
      assert_equal(3, line.num_points)
      assert_in_delta(101.0, line.point_n(1).z, 1e-9)
    end
  end

  def test_shipped_missing_m_fixture_is_reported_as_missing_array
    fixture_path = File.expand_path("missing_m_value_polyline/test", __dir__)

    RGeo::Shapefile::MeasureReader.open(fixture_path) do |archive|
      assert_equal(1, archive.num_records)
      record = archive.record_at(0)
      assert_equal(13, record.shape_type_code)
      assert(record.z_section_present?)
      refute(record.m_section_present?)
      assert_includes(archive.missing_m_array_records, record)
      assert(archive.issues.any? { |issue| issue.code == :missing_m_array })
      assert_equal([], archive.locate(0.0))
    end
  end

  def test_gap_in_one_part_is_not_bridged_from_neighbour_part
    path = write_multi_part_gap_archive("multi-part-gap")

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      record = archive.record_at(0)

      assert_equal(2, record.num_parts)
      assert_equal(3, archive.segments.size)
      assert_equal(2, record.parts[0].segments.size)
      assert_equal(1, record.parts[1].segments.size)

      assert_equal([:invalid_m, :invalid_m], record.parts[0].segments.map(&:status))
      assert_equal(:measured, record.parts[1].segments.first.status)

      gap_hits = archive.locate(5.0)
      assert_equal([], gap_hits)

      neighbour_hits = archive.locate(105.0)
      assert_equal(1, neighbour_hits.size)
      hit = neighbour_hits.first
      assert_equal(0, hit.record_index)
      assert_equal(1, hit.part_index)
      assert_equal(0, hit.segment_index)
      assert_in_delta(105.0, hit.x, 1e-12)
      assert_in_delta(100.0, hit.y, 1e-12)
      assert_equal("LINESTRING (100.0 100.0, 110.0 100.0)", hit.segment_geometry.as_text)

      archive.locate(105.0).each do |candidate|
        assert_equal(candidate.segment.part.index, candidate.part_index)
        edge_count = record.parts[candidate.part_index].vertices.size - 1
        assert(candidate.segment_index < edge_count)
      end
    end
  end

  def test_constant_measure_segment_returns_whole_segment
    path = write_return_survey_archive("return-survey")

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      hits = archive.locate(5.0)
      assert_equal(1, hits.size)
      hit = hits.first

      assert(hit.whole_segment?)
      assert_equal(:whole_segment, hit.kind)
      assert_nil(hit.fraction)
      assert_nil(hit.x)
      assert_nil(hit.y)
      assert_nil(hit.point)
      assert_nil(hit.coordinates)

      assert_equal([0, 0, 0], [hit.record_index, hit.part_index, hit.segment_index])
      assert_equal(5.0, hit.before.m)
      assert_equal(5.0, hit.after.m)
      assert_equal([[0.0, 0.0], [10.0, 0.0]], hit.segment.coordinates)
      assert_equal("LINESTRING (0.0 0.0, 10.0 0.0)", hit.segment_geometry.as_text)
      assert_equal("LINESTRING (0.0 0.0, 10.0 0.0)", hit.segment.geometry.as_text)
      assert(hit.segment.constant_measure?)

      single = archive.find_by_measure(5.0)
      assert_equal(hit.segment, single.segment)
    end
  end

  def test_combined_archive_keeps_records_and_scenarios_separate
    path = write_combined_archive("combined")

    RGeo::Shapefile::MeasureReader.open(path) do |archive|
      assert_equal(4, archive.num_records)

      hits_at_5 = archive.locate(5.0)
      assert_equal(2, hits_at_5.size)
      assert_equal([0, 3], hits_at_5.map(&:record_index))
      fold_hit = hits_at_5.find { |hit| hit.record_index == 0 }
      return_hit = hits_at_5.find { |hit| hit.record_index == 3 }
      assert_equal(0, fold_hit.segment_index)
      assert(return_hit.whole_segment?)

      hits_at_15 = archive.locate(15.0)
      assert_equal(1, hits_at_15.size)
      assert_equal([0, 0, 1], [hits_at_15.first.record_index, hits_at_15.first.part_index,
                               hits_at_15.first.segment_index])

      assert_equal(1, archive.missing_m_array_records.size)
      assert_equal(1, archive.invalid_m_vertices.size)

      block_result = nil
      RGeo::Shapefile::MeasureReader.open(path) do |reader|
        block_result = reader.locate(20.0)
      end
      assert_equal(1, block_result.size)
      assert_equal(1, block_result.first.segment_index)
    end
  end

  def test_record_option_attaches_evidence_to_legacy_records
    path = write_foldback_archive("attached")

    RGeo::Shapefile::Reader.open(path, measure_evidence: true) do |file|
      record = file.next
      refute_nil(record.measure_evidence)
      assert_equal(0, record.measure_evidence.index)
      assert_equal([0.0, 10.0, 20.0], record.measure_evidence.vertices.map(&:m))
    end

    RGeo::Shapefile::Reader.open(path) do |file|
      assert_nil(file.next.measure_evidence)
    end
  end

  def test_alternative_entry_constants_and_aliases_resolve
    path = write_foldback_archive("aliases")

    assert_equal(RGeo::Shapefile::MeasureReader, RGeo::Shapefile::MeasureIndex)
    assert_equal(RGeo::Shapefile::MeasureReader, RGeo::Shapefile::MeasureLocator)
    assert_equal(RGeo::Shapefile::MeasureReader, RGeo::Shapefile::MeasureEvidenceReader)

    index = RGeo::Shapefile::MeasureIndex.new(path)
    begin
      hit = index.locate_one(15.0)
      assert_equal(1, hit.segment_index)
      assert_equal("RGeo::Shapefile::MeasureMatch", hit.class.name)
      assert_equal(RGeo::Shapefile::MeasureLocation, RGeo::Shapefile::MeasureMatch)
    ensure
      index.close
    end
  end

  private

  def writer
    MeasureShapeWriter
  end

  def write_foldback_archive(name)
    parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    content = writer.polyline_content(23, parts, m_values: [0.0, 10.0, 20.0])
    bounds = writer.bounds_for(parts.flatten(1), m_values: [0.0, 10.0, 20.0])
    writer.write_archive(@tmpdir, name, [content], shape_type_code: 23, bounds: bounds)
    File.join(@tmpdir, name)
  end

  def write_invalid_middle_archive(name)
    parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    m_values = [0.0, INVALID_M, 20.0]
    z_values = [1.0, 2.0, 3.0]
    content = writer.polyline_content(13, parts, z_values: z_values, m_values: m_values)
    bounds = writer.bounds_for(parts.flatten(1), z_values: z_values, m_bounds: [0.0, 20.0])
    writer.write_archive(@tmpdir, name, [content], shape_type_code: 13, bounds: bounds)
    File.join(@tmpdir, name)
  end

  def write_z_only_archive(name)
    parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    z_values = [100.0, 101.0, 102.0]
    content = writer.polyline_content(13, parts, z_values: z_values, include_m_section: false)
    points = parts.flatten(1)
    bounds = writer.bounds_for(points, z_values: z_values)
    writer.write_archive(@tmpdir, name, [content], shape_type_code: 13, bounds: bounds)
    File.join(@tmpdir, name)
  end

  def write_multi_part_gap_archive(name)
    parts = [
      [[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]],
      [[100.0, 100.0], [110.0, 100.0]]
    ]
    m_values = [0.0, INVALID_M, 20.0, 100.0, 110.0]
    content = writer.polyline_content(23, parts, m_values: m_values)
    points = parts.flatten(1)
    bounds = writer.bounds_for(points, m_bounds: [0.0, 20.0])
    writer.write_archive(@tmpdir, name, [content], shape_type_code: 23, bounds: bounds)
    File.join(@tmpdir, name)
  end

  def write_return_survey_archive(name)
    parts = [[[0.0, 0.0], [10.0, 0.0]]]
    m_values = [5.0, 5.0]
    content = writer.polyline_content(23, parts, m_values: m_values)
    bounds = writer.bounds_for(parts.flatten(1), m_values: m_values)
    writer.write_archive(@tmpdir, name, [content], shape_type_code: 23, bounds: bounds)
    File.join(@tmpdir, name)
  end

  def write_combined_archive(name)
    fold_parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    fold_content = writer.polyline_content(23, fold_parts, m_values: [0.0, 10.0, 20.0])
    fold_bounds = writer.bounds_for(fold_parts.flatten(1), m_values: [0.0, 10.0, 20.0])

    invalid_parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    invalid_content = writer.polyline_content(23, invalid_parts, m_values: [0.0, INVALID_M, 20.0])
    invalid_bounds = writer.bounds_for(invalid_parts.flatten(1), m_bounds: [0.0, 20.0])

    z_parts = [[[0.0, 0.0], [10.0, 0.0], [0.0, 0.0]]]
    z_content = writer.polyline_content(13, z_parts, z_values: [100.0, 101.0, 102.0],
                                         include_m_section: false)
    z_bounds = writer.bounds_for(z_parts.flatten(1), z_values: [100.0, 101.0, 102.0])

    return_parts = [[[0.0, 0.0], [10.0, 0.0]]]
    return_content = writer.polyline_content(23, return_parts, m_values: [5.0, 5.0])
    return_bounds = writer.bounds_for(return_parts.flatten(1), m_values: [5.0, 5.0])

    contents = [fold_content, invalid_content, z_content, return_content]
    writer.write_archive(@tmpdir, name, contents, shape_type_code: 23, bounds: fold_bounds)
    File.join(@tmpdir, name)
  end
end
