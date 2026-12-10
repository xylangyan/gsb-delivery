# frozen_string_literal: true

module RGeo
  module Shapefile
    # A point read from a shapefile record, preserving whether its Z value
    # was actually present in the file. A two-dimensional record yields
    # z == nil and z_measured? == false; it is never interpreted as z == 0.
    class ShapePoint
      attr_reader :x, :y, :z

      def initialize(x_, y_, z_ = nil, measured_ = false)
        @x = x_
        @y = y_
        @z = z_
        @z_measured = measured_ ? true : false
      end

      def z_measured?
        @z_measured
      end
      alias measured_z? z_measured?

      def xy
        [@x, @y]
      end

      def coordinates
        z_measured? ? [@x, @y, @z] : [@x, @y]
      end

      def to_h
        {
          x: @x,
          y: @y,
          z: @z,
          z_measured: z_measured?
        }
      end
    end

    # One terminal of an original part. Endpoints are deliberately identified
    # by their physical source record, part, and side rather than by XY alone:
    # two records can share an XY coordinate at different elevations and are
    # still distinct endpoints until an approved junction joins them.
    class Endpoint
      SIDES = [:start, :end].freeze

      attr_reader :source, :record_index, :part_index, :side, :point, :part

      def initialize(source_, record_index_, part_index_, side_, point_, part_ = nil)
        raise ArgumentError, "side must be :start or :end" unless SIDES.include?(side_)
        @source = source_
        @record_index = record_index_
        @part_index = part_index_
        @side = side_
        @point = point_
        @part = part_
      end

      def x
        @point.x
      end

      def y
        @point.y
      end

      def z
        @point.z
      end

      def z_measured?
        @point.z_measured?
      end
      alias measured_z? z_measured?

      def key
        [@source, @record_index, @part_index, @side]
      end

      def id
        "#{@source}:#{@record_index}:#{@part_index}:#{@side}"
      end
      alias to_s id

      def line_id
        "#{@source}:#{@record_index}:#{@part_index}"
      end

      def other_side
        @side == :start ? :end : :start
      end

      def to_h
        {
          id: id,
          source: @source,
          record_index: @record_index,
          part_index: @part_index,
          side: @side,
          x: x,
          y: y,
          z: z,
          z_measured: z_measured?,
          line_id: line_id
        }
      end
    end

    # An original part. It is a single undirected edge between its first and
    # last point. Interior vertices and interior crossings do not create
    # network nodes.
    class Part
      attr_reader :source, :record_index, :part_index, :points, :shape_type,
                  :record_offset, :record_length

      def initialize(source_, record_index_, part_index_, points_, shape_type_,
                     record_offset_ = nil, record_length_ = nil)
        @source = source_
        @record_index = record_index_
        @part_index = part_index_
        @points = points_
        @shape_type = shape_type_
        @record_offset = record_offset_
        @record_length = record_length_
        @start = Endpoint.new(@source, @record_index, @part_index, :start, @points.first, self)
        @end = Endpoint.new(@source, @record_index, @part_index, :end, @points.last, self)
      end

      attr_reader :start, :end

      def num_points
        @points.size
      end

      def id
        "#{@source}:#{@record_index}:#{@part_index}"
      end
      alias to_s id

      def z_measured?
        !@points.empty? && @points.any? { |point_| point_.z_measured? }
      end
      alias measured_z? z_measured?

      def endpoints
        [@start, @end]
      end

      def endpoint(side_)
        case side_.to_sym
        when :start then @start
        when :end then @end
        else raise ArgumentError, "unknown endpoint side #{side_.inspect}"
        end
      end

      def coordinates
        @points.map(&:coordinates)
      end

      def to_h
        {
          id: id,
          source: @source,
          record_index: @record_index,
          part_index: @part_index,
          shape_type: @shape_type,
          z_measured: z_measured?,
          start: @start.to_h,
          end: @end.to_h,
          num_points: num_points,
          coordinates: coordinates,
          record_offset: @record_offset,
          record_length: @record_length
        }
      end
    end

    # Reads the terminal coordinates of original PolyLine parts straight from
    # a shapefile's .shp/.shx bytes. It intentionally does not use the RGeo
    # geometry factory, so a two-dimensional record remains distinguishable
    # from a measured Z equal to zero.
    class EndpointScanner
      NODATA_LIMIT = -1e38
      POLYLINE_TYPES = [3, 13, 23].freeze

      attr_reader :path, :source

      def initialize(path_, source_ = nil)
        @path = path_.to_s.sub(/\.shp\z/i, "")
        @source = source_ || ::File.basename(@path)
        raise ArgumentError, "shapefile not found: #{@path}.shp" unless ::File.file?("#{@path}.shp")
      end

      # Returns [parts, endpoints] found in the file.
      def scan
        parts_ = []
        record_indexes_ = _record_indexes
        ::File.open("#{@path}.shp", "rb:ascii-8bit") do |file_|
          record_indexes_.each do |record_index_, offset_words_, length_words_|
            file_.seek(offset_words_ * 2)
            record_header_ = file_.read(8)
            break unless record_header_ && record_header_.bytesize == 8
            content_ = file_.read(length_words_ * 2)
            next unless content_ && content_.bytesize >= 4
            shape_type_ = content_[0, 4].unpack("V").first
            next unless POLYLINE_TYPES.include?(shape_type_)
            parts_ += _read_polyline_record(content_, shape_type_, record_index_,
                                            offset_words_ * 2, length_words_ * 2)
          end
        end
        endpoints_ = parts_.flat_map(&:endpoints)
        [parts_, endpoints_]
      end

      private

      def _record_indexes
        if ::File.file?("#{@path}.shx")
          shx_ = ::File.binread("#{@path}.shx")
          length_words_ = shx_[24, 4].unpack("N").first
          count_ = (length_words_ * 2 - 100) / 8
          count_.times.map do |i_|
            offset_ = shx_[100 + i_ * 8, 4].unpack("N").first
            content_length_ = shx_[104 + i_ * 8, 4].unpack("N").first
            [i_, offset_, content_length_]
          end
        else
          _sequential_record_indexes
        end
      end

      def _sequential_record_indexes
        shp_ = ::File.binread("#{@path}.shp")
        indexes_ = []
        offset_words_ = 50
        index_ = 0
        while offset_words_ * 2 < shp_.bytesize
          header_ = shp_[offset_words_ * 2, 8]
          break unless header_ && header_.bytesize == 8
          content_length_ = header_[4, 4].unpack("N").first
          indexes_ << [index_, offset_words_, content_length_]
          offset_words_ += 4 + content_length_
          index_ += 1
        end
        indexes_
      end

      def _read_polyline_record(content_, shape_type_, record_index_, offset_, length_)
        num_parts_ = content_[36, 4].unpack("V").first
        num_points_ = content_[40, 4].unpack("V").first
        return [] if num_parts_.nil? || num_points_.nil?
        part_indexes_ = content_[44, num_parts_ * 4].unpack("V#{num_parts_}")
        return [] unless part_indexes_ && part_indexes_.size == num_parts_
        point_offset_ = 44 + num_parts_ * 4
        xy_values_ = content_[point_offset_, num_points_ * 16].unpack("E#{num_points_ * 2}")
        return [] if xy_values_.nil? || xy_values_.size != num_points_ * 2

        z_values_ = nil
        if shape_type_ == 13
          z_offset_ = point_offset_ + num_points_ * 16
          # Skip the Z range (two doubles) and read the per-point Z array.
          z_values_ = content_[z_offset_ + 16, num_points_ * 8].unpack("E#{num_points_}")
        end

        points_ = num_points_.times.map do |i_|
          x_ = xy_values_[i_ * 2]
          y_ = xy_values_[i_ * 2 + 1]
          if z_values_
            z_ = z_values_[i_]
            measured_ = !z_.nil? && z_ >= NODATA_LIMIT
            z_ = nil unless measured_
          else
            z_ = nil
            measured_ = false
          end
          ShapePoint.new(x_, y_, z_, measured_)
        end

        parts_ = []
        part_indexes_.each_with_index do |first_index_, part_index_|
          last_index_ = part_indexes_[part_index_ + 1] || num_points_
          part_points_ = points_[first_index_...last_index_] || []
          next if part_points_.empty?
          parts_ << Part.new(@source, record_index_, part_index_, part_points_,
                             shape_type_, offset_, length_)
        end
        parts_
      end
    end

    # Holds the raw records/parts scanned from one or more shapefiles. A
    # source is scanned exactly once when it is added; later junction work
    # never re-reads the geometry.
    class Inventory
      attr_reader :sources

      def initialize(sources_ = nil)
        @sources = {}
        @parts = []
        @endpoints = []
        @parts_by_source = {}
        @endpoint_index = {}
        sources_.each { |source_, path_| add_source(path_, source_) } if sources_.is_a?(Hash)
        Array(sources_).each { |path_| add_source(path_) } if sources_.is_a?(Array)
      end

      def self.from_files(paths_)
        new(paths_)
      end

      def add_source(path_, name_ = nil)
        source_ = (name_ || ::File.basename(path_.to_s.sub(/\.shp\z/i, ""))).to_s
        raise ArgumentError, "source #{source_.inspect} already loaded" if @sources.key?(source_)
        parts_, endpoints_ = EndpointScanner.new(path_, source_).scan
        @sources[source_] = path_.to_s
        @parts += parts_
        @endpoints += endpoints_
        endpoints_.each { |endpoint_| @endpoint_index[endpoint_.key] = endpoint_ }
        @parts_by_source[source_] = parts_
        self
      end
      alias add add_source
      alias load add_source
      alias scan add_source

      def add_sources(paths_, prefix_ = nil)
        paths_.each do |path_|
          add_source(path_, prefix_ ? "#{prefix_}#{::File.basename(path_.to_s.sub(/\.shp\z/i, ""))}" : nil)
        end
        self
      end

      def empty?
        @parts.empty?
      end

      def parts(source_ = nil)
        return @parts unless source_
        @parts_by_source[source_.to_s] || []
      end

      def endpoints(source_ = nil)
        if source_
          parts(source_).flat_map(&:endpoints)
        else
          @endpoints
        end
      end

      def endpoints_by_source
        @sources.each_key.to_h { |source_| [source_, endpoints(source_)] }
      end

      def endpoint(*args_, **kwargs_)
        key_ = _normalize_endpoint_key(args_, kwargs_)
        found_ = _find_endpoint(key_)
        raise ArgumentError, "unknown endpoint " + key_.inspect unless found_
        found_
      end
      alias find_endpoint endpoint

      def part(*args_, **kwargs_)
        key_ = _normalize_part_key(args_, kwargs_)
        parts(key_[0]).find { |part_| part_.record_index == key_[1] && part_.part_index == key_[2] }
      end

      def source?(name_)
        @sources.key?(name_.to_s)
      end

      def source_path(name_)
        @sources[name_.to_s]
      end

      def to_h
        {
          sources: @sources.dup,
          parts: @parts.map(&:to_h),
          endpoints: @endpoints.map(&:to_h)
        }
      end

      private

      def _find_endpoint(key_)
        @endpoint_index[key_]
      end

      def _normalize_endpoint_key(args_, kwargs_)
        if args_.size == 1 && args_.first.is_a?(Endpoint)
          return args_.first.key
        end
        if args_.size == 1 && (args_.first.is_a?(Array) || args_.first.is_a?(String))
          value_ = args_.first
          if value_.is_a?(String)
            pieces_ = value_.split(":")
            return [pieces_[0], Integer(pieces_[1]), Integer(pieces_[2]), pieces_[3].to_sym]
          end
          return [value_[0].to_s, Integer(value_[1]), Integer(value_[2]), value_[3].to_sym]
        end
        source_ = kwargs_[:source] || args_[0]
        record_ = kwargs_[:record] || kwargs_[:record_index] || args_[1]
        part_ = kwargs_[:part] || kwargs_[:part_index] || args_[2]
        side_ = kwargs_[:side] || kwargs_[:endpoint] || args_[3] || :start
        [source_.to_s, Integer(record_), Integer(part_), side_.to_sym]
      end

      def _normalize_part_key(args_, kwargs_)
        if args_.size == 1 && args_.first.is_a?(Part)
          return [args_.first.source, args_.first.record_index, args_.first.part_index]
        end
        [kwargs_[:source] || args_[0].to_s,
         Integer(kwargs_[:record] || kwargs_[:record_index] || args_[1]),
         Integer(kwargs_[:part] || kwargs_[:part_index] || args_[2])]
      end
    end

    EndpointInventory = Inventory
  end
end
