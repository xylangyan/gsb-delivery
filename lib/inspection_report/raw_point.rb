# frozen_string_literal: true

require_relative "dimension"
require_relative "interval"

module InspectionReport
  # 一条原始复测记录（实际原始点）。
  # 新记录通常五要素齐全；只有平面观测的旧记录 height/mileage 为 nil，
  # 仍可用于平面工单。
  class RawPoint
    DIMENSION_FIELDS = {
      Dimension::X => :x,
      Dimension::Y => :y,
      Dimension::MILEAGE => :mileage,
      Dimension::HEIGHT => :height
    }.freeze

    attr_reader :id, :station, :segment, :name, :x, :y, :height, :mileage,
                :source, :provenance, :approved, :observed_at, :supersedes, :extra

    def initialize(attributes = {})
      attributes = attributes.to_h
      @id = attributes["id"] || attributes[:id]
      @station = string_or_nil(attributes["station"] || attributes[:station])
      @segment = string_or_nil(attributes["segment"] || attributes[:segment])
      @name = string_or_nil(attributes["name"] || attributes[:name])
      @x = coerce(attributes["x"] || attributes[:x])
      @y = coerce(attributes["y"] || attributes[:y])
      @height = coerce(attributes["height"] || attributes[:height])
      @mileage = coerce(attributes["mileage"] || attributes[:mileage])
      @source = string_or_nil(attributes["source"] || attributes[:source])
      @provenance = string_or_nil(attributes["provenance"] || attributes[:provenance])
      @approved = attributes.key?("approved") ? attributes["approved"] : attributes[:approved]
      @observed_at = attributes["observed_at"] || attributes[:observed_at]
      @supersedes = string_or_nil(attributes["supersedes"] || attributes[:supersedes])
      @extra = attributes.fetch("extra", attributes[:extra] || {})
      validate_identity!
    end

    def self.from_hash(data, index = nil)
      data = data.to_h
      data = data.merge("id" => data["id"] || data[:id] || "P#{index}") if index
      new(data)
    end

    def value_for(dimension)
      send(DIMENSION_FIELDS.fetch(dimension))
    end

    def present?(dimension)
      !value_for(dimension).nil?
    end

    def copy?
      @provenance == "copy" || @approved == false
    end

    def to_h
      result = {
        "id" => @id,
        "station" => @station,
        "segment" => @segment
      }
      result["name"] = @name if @name
      DIMENSION_FIELDS.each do |dimension, field|
        value = send(field)
        result[dimension] = value unless value.nil?
      end
      result["source"] = @source if @source
      result["provenance"] = @provenance if @provenance
      result["approved"] = @approved unless @approved.nil?
      result["observed_at"] = @observed_at if @observed_at
      result["supersedes"] = @supersedes if @supersedes
      result["extra"] = @extra unless @extra.empty?
      result
    end

    def inspect
      "RawPoint(#{@id} station=#{@station.inspect} segment=#{@segment.inspect} " \
        "x=#{@x} y=#{@y} height=#{@height} mileage=#{@mileage})"
    end

    private

    def coerce(value)
      InspectionReport.coerce_number(value)
    end

    def string_or_nil(value)
      return nil if value.nil?
      value.to_s
    end

    def validate_identity!
      raise ArgumentError, "原始点缺少 id" if @id.nil? || @id.to_s.empty?
      raise ArgumentError, "原始点 #{@id} 缺少工位号 station" if @station.nil?
      raise ArgumentError, "原始点 #{@id} 缺少原测段号 segment" if @segment.nil?
    end
  end

  # 一组原测点在四个维度上的实际范围，全部由实际值计算，不做零值默认。
  class RangeSet
    attr_reader :ranges

    def initialize(ranges = {})
      @ranges = ranges
    end

    def self.from_points(points)
      ranges = {}
      Dimension::ALL.each do |dimension|
        range = ValueRange.from_points(dimension, points)
        ranges[dimension] = range unless range.nil?
      end
      new(ranges)
    end

    def [](dimension)
      @ranges[dimension]
    end

    def each_dimension
      return enum_for(:each_dimension) unless block_given?
      @ranges.each { |dimension, range| yield dimension, range }
    end

    def empty?
      @ranges.empty?
    end

    # 平面范围四角的核对视图。角点上的里程/高度取该维度实际量测区间端点，
    # 来自原测点；任何情况下都不会把缺失里程读成 0。
    def plane_corners
      x_range = @ranges[Dimension::X]
      y_range = @ranges[Dimension::Y]
      return [] if x_range.nil? || y_range.nil?

      mileage_range = @ranges[Dimension::MILEAGE]
      height_range = @ranges[Dimension::HEIGHT]
      [
        corner("西南角", x_range.min, y_range.min, mileage_range&.min, height_range&.min),
        corner("东南角", x_range.max, y_range.min, mileage_range&.min, height_range&.min),
        corner("西北角", x_range.min, y_range.max, mileage_range&.max, height_range&.max),
        corner("东北角", x_range.max, y_range.max, mileage_range&.max, height_range&.max)
      ]
    end

    def to_h
      @ranges.transform_values(&:to_h)
    end

    def self.from_h(data)
      ranges = {}
      (data || {}).each do |dimension, range_data|
        next if range_data.nil?
        range_data = range_data.to_h
        ranges[dimension] = ValueRange.new(
          dimension,
          range_data["min"],
          range_data["max"],
          min_point_id: range_data["min_point_id"],
          max_point_id: range_data["max_point_id"],
          values: []
        )
      end
      new(ranges)
    end

    private

    def corner(label, x, y, mileage, height)
      {
        "corner" => label,
        Dimension::X => x,
        Dimension::Y => y,
        Dimension::MILEAGE => mileage,
        Dimension::HEIGHT => height
      }.compact
    end
  end
end
