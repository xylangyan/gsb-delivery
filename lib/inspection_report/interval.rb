# frozen_string_literal: true

module InspectionReport
  def self.coerce_number(value)
    return nil if value.nil?
    return value if value.is_a?(Numeric)
    text = value.to_s.strip
    return nil if text.empty?
    Float(text)
  rescue ArgumentError
    nil
  end

  # 签定的合法闭区间 [min, max]，边界值算合法。
  class Interval
    attr_reader :min, :max

    def initialize(min, max)
      @min = InspectionReport.coerce_number(min)
      @max = InspectionReport.coerce_number(max)
      raise ArgumentError, "区间下界缺失" if @min.nil?
      raise ArgumentError, "区间上界缺失" if @max.nil?
      raise ArgumentError, "区间下界 #{@min} 大于上界 #{@max}" if @min > @max
    end

    def self.from_h(data)
      return nil if data.nil?
      data = data.to_h unless data.respond_to?(:key?)
      new(data["min"] || data[:min], data["max"] || data[:max])
    end

    def include?(value)
      number = InspectionReport.coerce_number(value)
      return false if number.nil?
      @min <= number && number <= @max
    end

    # 返回 :ok / :below / :above
    def position_of(value)
      number = InspectionReport.coerce_number(value)
      return :missing if number.nil?
      return :below if number < @min
      return :above if number > @max
      :ok
    end

    def covers_range?(other_min, other_max)
      other_min = InspectionReport.coerce_number(other_min)
      other_max = InspectionReport.coerce_number(other_max)
      return false if other_min.nil? || other_max.nil?
      @min <= other_min && other_max <= @max
    end

    def ==(other)
      other.is_a?(Interval) && @min == other.min && @max == other.max
    end
    alias eql? ==

    def hash
      [@min, @max].hash
    end

    def to_h
      { "min" => @min, "max" => @max }
    end

    def inspect
      "#<InspectionReport::Interval [#{@min}, #{@max}]>"
    end

    def to_s
      "[#{@min}, #{@max}]"
    end
  end

  # 从实际原测点算出的某一维度量测范围，带最小/最大值的来源点号，保证每个数可回溯。
  class ValueRange
    attr_reader :dimension, :min, :max, :min_point_id, :max_point_id, :values

    def initialize(dimension, min, max, min_point_id:, max_point_id:, values:)
      @dimension = dimension
      @min = min
      @max = max
      @min_point_id = min_point_id
      @max_point_id = max_point_id
      @values = values
    end

    def self.from_points(dimension, points)
      present = points.select { |point| !point.value_for(dimension).nil? }
      return nil if present.empty?

      min_point = present.min_by { |point| InspectionReport.coerce_number(point.value_for(dimension)) }
      max_point = present.max_by { |point| InspectionReport.coerce_number(point.value_for(dimension)) }
      values = present.map { |point| point.value_for(dimension) }
      new(
        dimension,
        min_point.value_for(dimension),
        max_point.value_for(dimension),
        min_point_id: min_point.id,
        max_point_id: max_point.id,
        values: values
      )
    end

    def source_point_ids
      [@min_point_id, @max_point_id].compact.uniq
    end

    def offending_points(interval, points)
      points.select do |point|
        value = point.value_for(@dimension)
        !value.nil? && !interval.include?(value)
      end
    end

    def to_h
      {
        "dimension" => @dimension,
        "min" => @min,
        "max" => @max,
        "min_point_id" => @min_point_id,
        "max_point_id" => @max_point_id,
        "source_point_ids" => source_point_ids
      }
    end
  end
end
