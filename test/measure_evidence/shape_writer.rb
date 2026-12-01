# frozen_string_literal: true

require "fileutils"

# Minimal .shp/.shx writer for measure-evidence tests. It only supports
# the polyline/point layouts exercised by the measure scenarios and writes
# well-formed little-endian shape records.
module MeasureShapeWriter
  module_function

  INVALID_M = -1.7976931348623157e+308

  def write_archive(directory, name, contents, shape_type_code:, bounds:)
    FileUtils.mkdir_p(directory)
    shp_path = File.join(directory, "#{name}.shp")
    shx_path = File.join(directory, "#{name}.shx")

    records_blob = +""
    index_blob = +""
    offset_words = 50

    contents.each_with_index do |content, index|
      content_words = content.bytesize / 2
      records_blob << [index + 1, content_words].pack("NN")
      records_blob << content
      index_blob << [offset_words, content_words].pack("NN")
      offset_words += 4 + content_words
    end

    header_length_words = 50 + records_blob.bytesize / 2
    header = shape_header(shape_type_code, bounds, header_length_words)
    File.binwrite(shp_path, header + records_blob)

    index_length_words = 50 + index_blob.bytesize / 2
    index_header = shape_header(shape_type_code, bounds, index_length_words)
    File.binwrite(shx_path, index_header + index_blob)

    [shp_path, shx_path]
  end

  def shape_header(shape_type_code, bounds, length_words)
    header = +[9994].pack("N")
    header << ("\0" * 20)
    header << [length_words].pack("N")
    header << [1000].pack("V")
    header << [shape_type_code].pack("V")
    header << bounds.pack("E8")
    raise "bad header size #{header.bytesize}" unless header.bytesize == 100

    header
  end

  # Build a PolyLineM (23) or PolyLineZ (13) record content.
  #
  # parts: array of parts, each an array of [x, y] coordinate pairs.
  # m_values / z_values: flat arrays aligned with all vertices in part
  # order. For type 13, pass m_values: false (or omit) to write the Z
  # section without any M data area (truncated record). Pass
  # include_m_section: false explicitly for the same effect.
  def polyline_content(type, parts, m_values: nil, z_values: nil,
                       include_m_section: true)
    points = parts.flatten(1)
    num_points = points.size
    num_parts = parts.size
    part_starts = parts.each_with_index.map { |part, index| parts[0...index].sum(&:size) }

    xs = points.map { |point| point[0] }
    ys = points.map { |point| point[1] }

    content = +[type].pack("V")
    content << [xs.min, ys.min, xs.max, ys.max].pack("EEEE")
    content << [num_parts, num_points].pack("VV")
    content << part_starts.pack("V#{num_parts}")
    content << points.flat_map { |point| [point[0], point[1]] }.pack("E*")

    if type == 13 || type == 15
      zs = z_values || points.map { |point| point[2] || 0.0 }
      content << range_header(zs)
      content << zs.pack("E*")
      if include_m_section && m_values
        content << range_header(m_values)
        content << m_values.pack("E*")
      end
    elsif type == 23 || type == 25
      if include_m_section && m_values
        content << range_header(m_values)
        content << m_values.pack("E*")
      end
    end

    content
  end

  def range_header(values)
    finite = values.reject { |value| value.nil? || (value.respond_to?(:nan?) && value.nan?) }
    minimum = finite.empty? ? 0.0 : finite.min
    maximum = finite.empty? ? 0.0 : finite.max
    [minimum, maximum].pack("EE")
  end

  def bounds_for(points, m_values: nil, z_values: nil,
                 m_bounds: nil, z_bounds: nil)
    xs = points.map { |point| point[0] }
    ys = points.map { |point| point[1] }
    mmin, mmax =
      if m_bounds
        m_bounds
      elsif m_values
        [m_values.min, m_values.max]
      else
        [INVALID_M, INVALID_M]
      end
    zmin, zmax =
      if z_bounds
        z_bounds
      elsif z_values
        [z_values.min, z_values.max]
      else
        [0.0, 0.0]
      end
    [xs.min, ys.min, xs.max, ys.max, zmin, zmax, mmin, mmax]
  end
end
