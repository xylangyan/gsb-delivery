# frozen_string_literal: true

# Minimal ESRI shapefile writer for the synthetic network tests. It writes
# PolyLineZ (type 13) and PolyLine (type 3) records so the tests read real
# .shp/.shx bytes rather than in-memory stand-ins.
module ShapefileBuilder
  module_function

  def write_polyline(path_, records_, z:, m: false)
    type_ = z ? 13 : (m ? 23 : 3)
    shp_records_ = []
    shx_records_ = []
    offset_words_ = 50
    records_.each_with_index do |record_, index_|
      record_ = { points: record_ } if record_.is_a?(Array)
      parts_ = record_[:parts] || [record_[:points]]
      points_ = parts_.flat_map { |part_| part_ }
      content_ = [type_].pack("V")
      content_ += _bbox(points_).pack("E4")
      content_ += [parts_.size, points_.size].pack("VV")
      indexes_ = []
      cursor_ = 0
      parts_.each do |part_|
        indexes_ << cursor_
        cursor_ += part_.size
      end
      content_ += indexes_.pack("V#{indexes_.size}")
      content_ += points_.flat_map { |point_| [point_[0], point_[1]] }.pack("E#{points_.size * 2}")
      if z
        zs_ = points_.map { |point_| point_[2] || 0.0 }
        content_ += [zs_.min, zs_.max].pack("EE")
        content_ += zs_.pack("E#{zs_.size}")
      end
      if m
        ms_ = points_.map { |point_| point_[3] || 0.0 }
        content_ += [ms_.min, ms_.max].pack("EE")
        content_ += ms_.pack("E#{ms_.size}")
      end
      length_words_ = content_.bytesize / 2
      shp_records_ << [index_ + 1, length_words_, content_]
      shx_records_ << [offset_words_, length_words_]
      offset_words_ += 4 + length_words_
    end

    total_words_ = 50 + shp_records_.sum { |_, length_, _| 4 + length_ }
    header_ = _header(total_words_, records_, z: z, shape_type: type_)
    shp_ = header_.dup
    shp_records_.each do |record_number_, length_, content_|
      shp_ << [record_number_, length_].pack("NN")
      shp_ << content_
    end
    shx_ = _header(50 + shx_records_.size * 4, records_, z: z, shape_type: type_)
    shx_records_.each { |offset_, length_| shx_ << [offset_, length_].pack("NN") }
    File.binwrite("#{path_}.shp", shp_)
    File.binwrite("#{path_}.shx", shx_)
    path_
  end

  def _header(file_words_, records_, z:, shape_type: 13)
    points_ = records_.flat_map do |record_|
      record_ = { points: record_ } if record_.is_a?(Array)
      parts_ = record_[:parts] || [record_[:points]]
      parts_.flat_map { |part_| part_ }
    end
    bbox_ = _bbox(points_)
    zs_ = z ? points_.map { |point_| point_[2] || 0.0 } : []
    header_ = [9994, 0, 0, 0, 0, 0, file_words_].pack("N7")
    header_ += [1000, shape_type].pack("V2")
    header_ += bbox_.pack("E4")
    header_ += (z ? [zs_.min, zs_.max].pack("E2") : [0.0, 0.0].pack("E2"))
    header_ += [0.0, 0.0].pack("E2")
    raise "bad header #{header_.bytesize}" unless header_.bytesize == 100
    header_
  end

  def _bbox(points_)
    xs_ = points_.map { |point_| point_[0] }
    ys_ = points_.map { |point_| point_[1] }
    [xs_.min, ys_.min, xs_.max, ys_.max]
  end
end
