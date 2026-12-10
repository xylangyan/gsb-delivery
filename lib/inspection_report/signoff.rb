# frozen_string_literal: true

require "yaml"
require_relative "dimension"
require_relative "interval"
require_relative "raw_point"

module InspectionReport
  # 通行签单中“逐段”的签认口径：某原测段在某类工单下各维度的合法区间。
  class SegmentCriterion
    attr_reader :segment, :name, :work_order, :intervals, :sheet_id,
                :approval_id, :issued_at

    def initialize(attributes = {})
      attributes = attributes.to_h
      @segment = attributes["segment"] || attributes[:segment]
      @name = attributes["name"] || attributes[:name]
      @work_order = (attributes["work_order"] || attributes[:work_order] || Dimension::WORK_ORDER_FULL).to_s
      raise ArgumentError, "签认口径缺少 segment" if @segment.nil? || @segment.to_s.empty?

      raw_intervals = attributes["intervals"] || attributes[:intervals] || {}
      @intervals = {}
      raw_intervals.to_h.each do |dimension, bounds|
        dimension = dimension.to_s
        @intervals[dimension] = bounds.is_a?(Interval) ? bounds : Interval.from_h(bounds)
      end

      @sheet_id = attributes["sheet_id"] || attributes[:sheet_id]
      @approval_id = attributes["approval_id"] || attributes[:approval_id]
      @issued_at = attributes["issued_at"] || attributes[:issued_at]
    end

    def required_dimensions
      Dimension.required_dimensions(@work_order)
    end

    def legal_interval(dimension)
      @intervals[dimension.to_s]
    end

    # 同名同平面范围指纹：用于识别补签里的抄件。
    def plane_fingerprint
      x = legal_interval(Dimension::X)
      y = legal_interval(Dimension::Y)
      [@name.to_s, x&.min, x&.max, y&.min, y&.max].map(&:to_s).freeze
    end

    def same_plane_range?(other)
      return false unless other.is_a?(SegmentCriterion)
      @name.to_s == other.name.to_s &&
        legal_interval(Dimension::X) == other.legal_interval(Dimension::X) &&
        legal_interval(Dimension::Y) == other.legal_interval(Dimension::Y)
    end

    def to_h
      {
        "segment" => @segment,
        "name" => @name,
        "work_order" => @work_order,
        "intervals" => @intervals.transform_values(&:to_h),
        "sheet_id" => @sheet_id,
        "approval_id" => @approval_id,
        "issued_at" => @issued_at
      }.compact
    end

    def self.from_h(data)
      new(data)
    end
  end

  # 一张通行签单（原件或补签），包含若干逐段口径。
  class SignOffSheet
    attr_reader :id, :kind, :provenance, :approved, :approval_id, :issued_at,
                :shift, :entries

    def initialize(attributes = {})
      attributes = attributes.to_h
      @id = attributes["id"] || attributes[:id]
      @kind = (attributes["kind"] || attributes[:kind] || "original").to_s
      @provenance = attributes["provenance"] || attributes[:provenance]
      @approved = attributes.key?("approved") ? attributes["approved"] : attributes[:approved]
      @approval_id = attributes["approval_id"] || attributes[:approval_id]
      @issued_at = attributes["issued_at"] || attributes[:issued_at]
      @shift = attributes["shift"] || attributes[:shift]
      @entries = (attributes["entries"] || attributes[:entries] || []).map do |entry|
        entry.is_a?(SegmentCriterion) ? entry : SegmentCriterion.new(entry.merge("sheet_id" => @id, "approval_id" => @approval_id, "issued_at" => @issued_at))
      end
      raise ArgumentError, "签单缺少 id" if @id.nil? || @id.to_s.empty?
    end

    # 没有任何抄件标记且未显式驳回的签单视为获准原件；
    # provenance=copy 或 approved=false 的补签抄件不得参与判定。
    def authoritative?
      @provenance.to_s != "copy" && @approved != false
    end

    def copy?
      !authoritative?
    end

    def segment_criteria
      @entries
    end

    def to_h
      {
        "id" => @id,
        "kind" => @kind,
        "provenance" => @provenance,
        "approved" => @approved,
        "approval_id" => @approval_id,
        "issued_at" => @issued_at,
        "shift" => @shift,
        "entries" => @entries.map(&:to_h)
      }.compact
    end

    def self.from_h(data)
      new(data)
    end
  end

  # 合签范围：多个测段合并签署的包络区间。只作对账背景，
  # 绝不替代各原测段自己的签认合法区间。
  class JointRange
    attr_reader :id, :name, :segments, :intervals, :source

    def initialize(attributes = {})
      attributes = attributes.to_h
      @id = attributes["id"] || attributes[:id]
      @name = attributes["name"] || attributes[:name]
      @segments = Array(attributes["segments"] || attributes[:segments]).map(&:to_s)
      raw_intervals = attributes["intervals"] || attributes[:intervals] || {}
      @intervals = {}
      raw_intervals.to_h.each do |dimension, bounds|
        @intervals[dimension.to_s] = Interval.from_h(bounds)
      end
      @source = attributes["source"] || attributes[:source]
    end

    def to_h
      {
        "id" => @id,
        "name" => @name,
        "segments" => @segments,
        "intervals" => @intervals.transform_values(&:to_h),
        "source" => @source
      }.compact
    end
  end

  # 一个收件/补签数据包：原始点 + 签单 + 合签范围。
  class Packet
    attr_reader :shift, :points, :sheets, :joint_ranges, :path

    def initialize(attributes = {})
      attributes = attributes.to_h
      @shift = attributes["shift"] || attributes[:shift]
      @points = (attributes["points"] || attributes[:points] || []).each_with_index
                                .map { |point, index| RawPoint.from_hash(point, index + 1) }
      @sheets = (attributes["sheets"] || attributes[:sheets] || []).map do |sheet|
        sheet.is_a?(SignOffSheet) ? sheet : SignOffSheet.new(sheet)
      end
      @joint_ranges = (attributes["joint_ranges"] || attributes[:joint_ranges] || []).map do |range|
        range.is_a?(JointRange) ? range : JointRange.new(range)
      end
      @path = attributes["path"] || attributes[:path]
    end

    def authoritative_sheets
      @sheets.select(&:authoritative?)
    end

    def copy_sheets
      @sheets.select(&:copy?)
    end

    def effective_points
      @points.reject(&:copy?)
    end

    def self.load_file(path)
      data = YAML.safe_load(File.read(path), permitted_classes: [], aliases: true)
      data = {} if data.nil?
      data = { "points" => data } if data.is_a?(Array)
      data = data.to_h
      if data.key?("packet")
        packet = data["packet"]
        packet = { "points" => packet } if packet.is_a?(Array)
        data = packet.to_h
      end
      new(data.merge("path" => File.expand_path(path)))
    rescue Psych::SyntaxError => e
      raise ArgumentError, "YAML 解析失败 #{path}: #{e.message}"
    end

    # 从目录加载约定文件：raw_points.yaml(或 records.yaml)、
    # signoffs.yaml(或 signoff_sheets.yaml)、copies.yaml、joint_ranges.yaml。
    def self.load_dir(dir)
      dir = File.expand_path(dir)
      raise ArgumentError, "数据包目录不存在: #{dir}" unless File.directory?(dir)

      points = load_named_files(dir, %w[raw_points.yaml raw_points.yml records.yaml records.yml])
      sheets = load_named_files(dir, %w[signoffs.yaml signoffs.yml signoff_sheets.yaml signoff_sheets.yml])
      copies = load_named_files(dir, %w[copies.yaml copies.yml copy_signoffs.yaml])
      joint = load_named_files(dir, %w[joint_ranges.yaml joint_ranges.yml merged_ranges.yaml])

      point_data = points.flat_map { |data| extract_list(data, "points", "records") }
      sheet_data = sheets.flat_map { |data| extract_list(data, "sheets", "signoffs") }
      copy_data = copies.flat_map { |data| extract_list(data, "sheets", "signoffs", "copies") }
      joint_data = joint.flat_map { |data| extract_list(data, "joint_ranges", "ranges") }

      shift = [points, sheets, copies, joint].flatten.filter_map do |data|
        data.is_a?(Hash) ? data["shift"] : nil
      end.first

      new(
        "shift" => shift,
        "points" => point_data,
        "sheets" => sheet_data + copy_data.map { |entry| mark_copy_sheet(entry) },
        "joint_ranges" => joint_data,
        "path" => dir
      )
    end

    def self.load_any(path)
      if File.directory?(path)
        load_dir(path)
      else
        load_file(path)
      end
    end

    private_class_method def self.load_named_files(dir, names)
      names.filter_map do |name|
        candidate = File.join(dir, name)
        next unless File.file?(candidate)
        YAML.safe_load(File.read(candidate), permitted_classes: [], aliases: true) || {}
      end
    end

    private_class_method def self.extract_list(data, *keys)
      return [] if data.nil? || data.empty?
      return Array(data) if data.is_a?(Array)
      data = data.to_h
      keys.each do |key|
        value = data[key] || data[key.to_sym]
        return Array(value) unless value.nil?
      end
      data.values
    end

    private_class_method def self.mark_copy_sheet(entry)
      entry = entry.to_h
      entry["provenance"] ||= "copy"
      entry["approved"] ||= false
      entry
    end
  end
end
