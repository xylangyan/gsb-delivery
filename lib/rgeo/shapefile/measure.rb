# frozen_string_literal: true

require "rgeo"
require "rgeo/shapefile/reader"

module RGeo
  module Shapefile
    # Raised when a measure-evidence archive cannot be parsed as a
    # shapefile (for example, a missing or corrupted .shp header).
    class MeasureError < RGeo::Error::RGeoError
    end

    # A diagnostic entry produced while reading measure evidence.
    #
    # Three independent kinds of evidence are preserved:
    #
    # * structural + parse problems are collected as issues with
    #   <tt>severity: :error</tt>;
    # * a missing M data area is reported with code
    #   <tt>:missing_m_array</tt> on the affected {MeasureRecord};
    # * an original shapefile no-data M value is reported per vertex
    #   ({MeasureVertex#invalid_m?}) and as an
    #   <tt>:invalid_m_value</tt> issue.
    class MeasureIssue
      attr_reader :code, :message, :severity,
                  :record_index, :record_number,
                  :part_index, :vertex_index

      def initialize(code, message, severity: :warning, record_index: nil,
                     record_number: nil, part_index: nil, vertex_index: nil)
        @code = code
        @message = message
        @severity = severity
        @record_index = record_index
        @record_number = record_number
        @part_index = part_index
        @vertex_index = vertex_index
      end

      def error?
        @severity == :error
      end

      def warning?
        @severity == :warning
      end

      def to_h
        {
          code: @code,
          message: @message,
          severity: @severity,
          record_index: @record_index,
          record_number: @record_number,
          part_index: @part_index,
          vertex_index: @vertex_index
        }
      end
    end

    # One measured vertex, preserved exactly as stored in the .shp
    # record. The raw M value is never rewritten: a shapefile no-data
    # sentinel stays visible through {#m} and {#invalid_m?} instead of
    # being turned into zero.
    class MeasureVertex
      attr_reader :record_index, :record_number, :shape_type_code,
                  :part_index, :index, :global_index,
                  :x, :y, :z, :m, :m_present

      def initialize(record_index, record_number, shape_type_code,
                     part_index, index, global_index, x, y, z, m, m_present)
        @record_index = record_index
        @record_number = record_number
        @shape_type_code = shape_type_code
        @part_index = part_index
        @index = index
        @global_index = global_index
        @x = x
        @y = y
        @z = z
        @m = m
        @m_present = m_present
      end

      alias vertex_index index
      alias part_vertex_index index
      alias global_vertex_index global_index
      alias m_raw m
      alias m_present? m_present
      alias m_available? m_present

      # Returns true when the slot exists and holds a real measure.
      def m_valid?(nodata_limit = MeasureReader::NODATA_LIMIT, extra_invalid = [])
        return false unless @m_present && !@m.nil?
        !MeasureReader.invalid_measure?(@m, nodata_limit, extra_invalid)
      end

      # Returns true when the record carried an M slot whose value is the
      # original shapefile no-data marker (or another configured invalid
      # value). Such a vertex is evidence of a missing measurement, never
      # a measured zero.
      def invalid_m?(nodata_limit = MeasureReader::NODATA_LIMIT, extra_invalid = [])
        @m_present && !@m.nil? &&
          MeasureReader.invalid_measure?(@m, nodata_limit, extra_invalid)
      end

      alias nodata? invalid_m?
      alias no_data? invalid_m?

      # The raw M value when it is a valid measurement, otherwise nil.
      def valid_m(nodata_limit = MeasureReader::NODATA_LIMIT, extra_invalid = [])
        m_valid?(nodata_limit, extra_invalid) ? @m : nil
      end

      # A plain 2D RGeo point for this vertex. The geometry factory never
      # needs M support because the measure evidence lives on this object.
      def point(factory = nil)
        (factory || MeasureReader.default_factory).point(@x, @y)
      end

      def to_h
        {
          record_index: @record_index,
          record_number: @record_number,
          shape_type_code: @shape_type_code,
          part_index: @part_index,
          vertex_index: @index,
          global_vertex_index: @global_index,
          x: @x,
          y: @y,
          z: @z,
          m: @m,
          m_present: @m_present
        }
      end

      def [](key)
        hash = to_h
        return hash[key] if hash.key?(key)

        hash[key.to_s.to_sym]
      end
    end

    # A single part (ring/line) of a shape record, holding its vertices in
    # file order and the segments between consecutive vertices.
    class MeasurePart
      attr_reader :record, :index, :start_index, :end_index, :vertices, :segments

      def initialize(record, index, start_index, end_index, vertices, line_segments: true)
        @record = record
        @index = index
        @start_index = start_index
        @end_index = end_index
        @vertices = vertices
        @segments =
          if line_segments
            vertices.each_cons(2).each_with_index.map do |(start_vertex, end_vertex), segment_index|
              MeasureSegment.new(record, self, segment_index, start_vertex, end_vertex)
            end
          else
            []
          end
      end

      alias part_index index
    end

    # One original segment: the edge between two consecutive measured
    # vertices inside one part. Segments are never created across part
    # boundaries, so a gap in one part cannot be bridged using a
    # neighbouring part.
    class MeasureSegment
      attr_reader :record, :part, :segment_index, :start_vertex, :end_vertex

      def initialize(record, part, segment_index, start_vertex, end_vertex)
        @record = record
        @part = part
        @segment_index = segment_index
        @start_vertex = start_vertex
        @end_vertex = end_vertex
      end

      def record_index
        @record.index
      end

      def record_number
        @record.record_number
      end

      def part_index
        @part.index
      end

      alias edge_index segment_index

      # Measure availability of this edge:
      # * <tt>:measured</tt> - both endpoints carry valid M values;
      # * <tt>:invalid_m</tt> - at least one endpoint carries the raw
      #   no-data marker;
      # * <tt>:missing_m</tt> - the M array/section or a slot is absent.
      def status(nodata_limit = @record.reader.nodata_limit,
                extra_invalid = @record.reader.invalid_m_values)
        return :missing_m unless @start_vertex.m_present && @end_vertex.m_present
        if @start_vertex.invalid_m?(nodata_limit, extra_invalid) ||
           @end_vertex.invalid_m?(nodata_limit, extra_invalid)
          :invalid_m
        else
          :measured
        end
      end

      def measured?(nodata_limit = @record.reader.nodata_limit,
                    extra_invalid = @record.reader.invalid_m_values)
        status(nodata_limit, extra_invalid) == :measured
      end

      alias interpolable? measured?

      # True when both endpoint measures are equal (for example a return
      # survey that records M=5 at both ends of a segment). The segment
      # covers that measure along its whole planar length; no unique
      # interpolated point exists.
      def constant_measure?(nodata_limit = @record.reader.nodata_limit,
                           extra_invalid = @record.reader.invalid_m_values)
        measured?(nodata_limit, extra_invalid) && @start_vertex.m == @end_vertex.m
      end

      def m0
        @start_vertex.m
      end

      def m1
        @end_vertex.m
      end

      def coordinates
        [[@start_vertex.x, @start_vertex.y], [@end_vertex.x, @end_vertex.y]]
      end

      def geometry(factory = nil)
        factory ||= @record.reader.geometry_factory
        factory.line_string([@start_vertex.point(factory), @end_vertex.point(factory)])
      end

      alias line_string geometry
    end

    # One hit of a measure query, carrying the full provenance chain back
    # to the shape record, part, segment and the two measured vertices.
    #
    # For a normal interpolated edge {#kind} is
    # <tt>:interpolated</tt>, <tt>:start_vertex</tt> or
    # <tt>:end_vertex</tt>, and {#x}/{#y}/{#point} give the planar
    # location. For a constant-measure segment ({#whole_segment?}) the
    # whole edge is the answer: {#x} and {#point} are nil and
    # {#segment_geometry} returns the complete segment.
    class MeasureMatch
      attr_reader :segment, :measure, :kind, :fraction, :x, :y

      def initialize(segment, measure, kind, fraction, x, y)
        @segment = segment
        @measure = measure
        @kind = kind
        @fraction = fraction
        @x = x
        @y = y
      end

      def record_index
        @segment.record_index
      end

      def record_number
        @segment.record_number
      end

      def part_index
        @segment.part_index
      end

      def segment_index
        @segment.segment_index
      end

      alias edge_index segment_index
      alias edge segment

      def before
        @segment.start_vertex
      end

      def after
        @segment.end_vertex
      end

      alias from before
      alias to after
      alias start before
      alias finish after
      alias start_vertex before
      alias end_vertex after

      def whole_segment?
        @kind == :whole_segment
      end

      def interpolated?
        @kind == :interpolated
      end

      def at_start?
        @kind == :start_vertex
      end

      def at_end?
        @kind == :end_vertex
      end

      # The interpolated planar position as a plain 2D RGeo point, or nil
      # for a whole-segment (constant M) match.
      def point(factory = nil)
        return nil if @x.nil?
        (factory || @segment.record.reader.geometry_factory).point(@x, @y)
      end

      alias position point
      alias location point

      def coordinates
        @x.nil? ? nil : [@x, @y]
      end

      alias coords coordinates
      alias coordinate coordinates

      def segment_geometry(factory = nil)
        @segment.geometry(factory)
      end

      alias geometry segment_geometry

      def to_h
        {
          record_index: record_index,
          record_number: record_number,
          part_index: part_index,
          segment_index: segment_index,
          measure: @measure,
          kind: @kind,
          fraction: @fraction,
          x: @x,
          y: @y,
          start_vertex: before.to_h,
          end_vertex: after.to_h
        }
      end

      # Hash-style access to the provenance fields, accepting symbol or
      # string keys and the common accessor aliases.
      def [](key)
        normalized = key.to_s
        mapping = {
          "record" => record_index,
          "record_index" => record_index,
          "record_number" => record_number,
          "part" => part_index,
          "part_index" => part_index,
          "segment" => segment_index,
          "segment_index" => segment_index,
          "edge_index" => segment_index,
          "measure" => @measure,
          "m" => @measure,
          "kind" => @kind,
          "fraction" => @fraction,
          "x" => @x,
          "y" => @y,
          "point" => point,
          "coordinates" => coordinates,
          "before" => before,
          "after" => after,
          "start_vertex" => before,
          "end_vertex" => after,
          "segment_geometry" => segment_geometry
        }
        mapping[normalized]
      end
    end

    # The collection returned by {MeasureReader#locate}. It is a plain
    # Array of {MeasureMatch}s (so +each+, +map+, +first+, +size+ and
    # integer indexing work as expected); when a query yields exactly one
    # hit, provenance accessors such as +record_index+, +segment_index+
    # or +point+ are also forwarded to that single match, letting callers
    # treat a unique lookup as one location without losing collection
    # semantics for fold-back queries that return several hits.
    class MeasureQueryResult < Array
      def [](key, *rest)
        if key.is_a?(Integer) || key.respond_to?(:to_int)
          return super(key, *rest)
        end

        sole_match[key] if size == 1
      end

      def method_missing(name, *arguments, &block)
        if size == 1 && sole_match.respond_to?(name)
          sole_match.public_send(name, *arguments, &block)
        else
          super
        end
      end

      def respond_to_missing?(name, include_private = false)
        (size == 1 && sole_match.respond_to?(name)) || super
      end

      private

      def sole_match
        first
      end
    end

    # Raw measure evidence for one shapefile record.
    class MeasureRecord
      attr_reader :reader, :index, :record_number, :shape_type_code, :shape_type,
                  :part_starts, :vertices, :parts, :segments, :issues

      attr_accessor :num_parts, :num_points,
                    :m_section_present, :m_array_complete, :z_section_present,
                    :m_min, :m_max, :z_min, :z_max

      def initialize(reader, index, record_number, shape_type_code)
        @reader = reader
        @index = index
        @record_number = record_number
        @shape_type_code = shape_type_code
        @shape_type = MeasureReader::SHAPE_TYPE_NAMES[shape_type_code]
        @part_starts = []
        @vertices = []
        @parts = []
        @segments = []
        @issues = []
        @num_parts = 0
        @num_points = 0
        @m_section_present = false
        @m_array_complete = false
        @z_section_present = false
      end

      alias record_index index
      alias number record_number

      def add_issue(code, message, **locations)
        issue = MeasureIssue.new(
          code, message,
          record_index: @index,
          record_number: @record_number,
          **locations
        )
        @issues << issue
        issue
      end

      def errors
        @issues.select(&:error?)
      end

      def warnings
        @issues.select(&:warning?)
      end

      def m_section_present?
        @m_section_present
      end

      alias has_m_array? m_section_present?
      alias m_data? m_section_present?
      alias has_m? m_section_present?

      def m_array_complete?
        @m_array_complete
      end

      def z_section_present?
        @z_section_present
      end

      alias has_z? z_section_present?

      def add_part(part)
        @parts << part
        @vertices.concat(part.vertices)
        @segments.concat(part.segments)
      end

      def invalid_m_vertices(nodata_limit: @reader.nodata_limit,
                             extra_invalid: @reader.invalid_m_values)
        @vertices.select { |vertex| vertex.invalid_m?(nodata_limit, extra_invalid) }
      end

      def to_h
        {
          record_index: @index,
          record_number: @record_number,
          shape_type_code: @shape_type_code,
          shape_type: @shape_type,
          num_parts: @num_parts,
          num_points: @num_points,
          m_section_present: @m_section_present,
          m_array_complete: @m_array_complete,
          z_section_present: @z_section_present,
          invalid_m_vertices: invalid_m_vertices.map(&:to_h),
          issues: @issues.map(&:to_h)
        }
      end
    end

    # Reads shapefile M (measure) arrays directly from the .shp bytes and
    # builds a queryable evidence index.
    #
    # This reader is intentionally independent of the caller's RGeo
    # geometry factory: a workstation whose factory only supports 2D
    # geometry can still run measure queries and receive plain numeric
    # coordinates plus provenance. The legacy {Reader} path is unchanged
    # and continues to build ordinary geometries the original way.
    #
    # @example Fold-back trajectory
    #   RGeo::Shapefile::MeasureReader.open("trajectory") do |archive|
    #     archive.locate(5.0).each do |hit|
    #       puts [hit.record_index, hit.part_index, hit.segment_index].inspect
    #       puts hit.before.m, hit.after.m
    #     end
    #   end
    class MeasureReader
      include Enumerable

      # Values at or below this limit are shapefile no-data markers
      # (the gem's reader uses the same -1e38 convention).
      NODATA_LIMIT = Reader::NODATA_LIMIT

      DEFAULT_TOLERANCE = 1e-9

      SHAPE_TYPE_NAMES = {
        1 => :point,
        3 => :polyline,
        5 => :polygon,
        8 => :multipoint,
        11 => :point_z,
        13 => :polyline_z,
        15 => :polygon_z,
        18 => :multipoint_z,
        21 => :point_m,
        23 => :polyline_m,
        25 => :polygon_m,
        28 => :multipoint_m,
        31 => :multipatch
      }.freeze

      M_SHAPE_TYPES = [11, 13, 15, 18, 21, 23, 25, 28, 31].freeze

      POLYLINE_LIKE_TYPES = [3, 5, 13, 15, 23, 25].freeze

      BOUND_NAMES = %i[xmin ymin xmax ymax zmin zmax mmin mmax].freeze

      attr_reader :base_path, :path, :shape_type_code, :bounds,
                  :records, :segments, :file_errors,
                  :nodata_limit, :invalid_m_values, :tolerance

      # Open a measure-evidence reader. The path may include or omit the
      # <tt>.shp</tt> extension. A block form closes the reader
      # automatically.
      def self.open(path, options = {}, &block)
        reader = new(path, options)
        if block
          begin
            yield reader
          ensure
            reader.close
          end
        else
          reader
        end
      end

      def initialize(path, options = {})
        base = path.to_s.sub(/\.shp\z/i, "")
        @base_path = base
        @path = "#{base}.shp"
        @nodata_limit = options[:nodata_limit] || options[:m_nodata_limit] || NODATA_LIMIT
        @invalid_m_values = Array(options[:invalid_m_values] || options[:extra_invalid_m] || [])
        @tolerance = options[:tolerance] || DEFAULT_TOLERANCE
        @geometry_factory = options[:geometry_factory] || options[:factory]
        @records = []
        @segments = []
        @file_errors = []
        @opened = true
        parse!
        @segments = @records.flat_map(&:segments)
      end

      # Close the reader. All evidence is held in memory after parsing,
      # so this only marks the reader closed.
      def close
        @opened = false
      end

      def open?
        @opened
      end

      def num_records
        @records.size
      end

      alias size num_records
      alias length num_records
      alias count_records num_records

      def each(&block)
        return to_enum(:each) { @records.size } unless block_given?
        @records.each { |record| yield record }
        self
      end

      # Return the evidence for the 0-based record index (the same index
      # used by {Reader#get} and {Reader::Record#index}).
      def record_at(index)
        @records[index]
      end

      alias get record_at
      alias [] record_at
      alias record_evidence record_at
      alias evidence record_at

      # Every issue from every record plus file-level parse errors.
      def issues
        @file_errors + @records.flat_map(&:issues)
      end

      # Only severity :error diagnostics (structural/truncation problems).
      def errors
        @file_errors.select(&:error?) + @records.flat_map(&:errors)
      end

      # All vertices carrying the original invalid M marker.
      def invalid_m_vertices
        @records.flat_map { |record| record.invalid_m_vertices(nodata_limit: @nodata_limit, extra_invalid: @invalid_m_values) }
      end

      # Records whose shape type carries M but whose record bytes contain
      # no M data area at all (for example a PolyLineZ truncated after
      # the Z array).
      def missing_m_array_records
        @records.select { |record| M_SHAPE_TYPES.include?(record.shape_type_code) && !record.m_section_present? }
      end

      alias records_without_m missing_m_array_records
      alias m_array_missing_records missing_m_array_records

      # Locate every segment whose measure interval contains
      # +measure_value+. Returns an array of {MeasureMatch} in archive
      # order (record, part, segment). A fold-back trajectory can yield
      # several hits for one measure; each hit carries its own provenance.
      def locate(measure_value, options = {})
        tolerance = options[:tolerance] || @tolerance
        limit = options[:nodata_limit] || @nodata_limit
        extra = options[:invalid_m_values] || @invalid_m_values
        hits = []
        @segments.each do |segment|
          next unless segment.status(limit, extra) == :measured

          m0 = segment.m0
          m1 = segment.m1
          low = [m0, m1].min
          high = [m0, m1].max
          next if measure_value < low - tolerance || measure_value > high + tolerance

          hits << build_match(segment, measure_value, m0, m1)
        end
        MeasureQueryResult.new(hits)
      end

      alias locate_all locate
      alias query locate
      alias search locate
      alias find_matches locate
      alias matches_for locate
      alias measure_locate locate

      # Return the first matching segment, or nil.
      def find(measure_value, options = {})
        locate(measure_value, options).first
      end

      alias locate_one find
      alias find_one find
      alias query_one find
      alias find_by_measure find
      alias locate_by_measure find

      def geometry_factory
        @geometry_factory ||= RGeo::Cartesian.simple_factory
      end

      # The default 2D factory used for convenience geometries when the
      # caller supplies none. It never stores M.
      def self.default_factory
        @default_factory ||= RGeo::Cartesian.simple_factory
      end

      # Shapefile no-data rule: NaN, values at/below -1e38 (which
      # includes the -Float::MAX sentinel writers use for an absent M
      # range), or caller-configured exact invalid values.
      def self.invalid_measure?(value, nodata_limit = NODATA_LIMIT, extra_invalid = [])
        return true if value.nil?
        return true if value.respond_to?(:nan?) && value.nan?
        return true if value <= nodata_limit
        extra_invalid.include?(value)
      end

      private

      def build_match(segment, measure_value, m0, m1)
        if m0 == m1
          return MeasureMatch.new(segment, measure_value, :whole_segment, nil, nil, nil)
        end

        fraction = (measure_value - m0) / (m1 - m0)
        fraction = 0.0 if fraction < 0.0
        fraction = 1.0 if fraction > 1.0

        start_vertex = segment.start_vertex
        end_vertex = segment.end_vertex
        x = start_vertex.x + (end_vertex.x - start_vertex.x) * fraction
        y = start_vertex.y + (end_vertex.y - start_vertex.y) * fraction

        kind =
          if fraction <= 0.0
            :start_vertex
          elsif fraction >= 1.0
            :end_vertex
          else
            :interpolated
          end

        MeasureMatch.new(segment, measure_value, kind, fraction, x, y)
      end

      def parse!
        file = ::File.open(@path, "rb:ascii-8bit")
        begin
          header = file.read(100)
          if header.nil? || header.bytesize < 100
            raise MeasureError, "Truncated shapefile header: #{@path}"
          end

          file_code, file_length_words, _version, shape_type_code, *bounds_values =
            header.unpack("Nx20NVVE8")
          unless file_code == 9994
            raise MeasureError, "#{@path} is not a shapefile (file code #{file_code})"
          end

          @shape_type_code = shape_type_code
          @bounds = BOUND_NAMES.each_with_index.to_h { |name, index| [name, bounds_values[index]] }

          record_index = 0
          while (record_header = file.read(8))
            if record_header.bytesize < 8
              @file_errors << MeasureIssue.new(
                :truncated_record_header,
                "Record header truncated at byte #{file.pos}",
                severity: :error,
                record_index: record_index
              )
              break
            end

            record_number, content_words = record_header.unpack("NN")
            content_size = content_words * 2
            content = file.read(content_size)
            if content.nil? || content.bytesize < content_size
              readable = content.nil? ? 0 : content.bytesize
              @file_errors << MeasureIssue.new(
                :truncated_record,
                "Record #{record_number} declares #{content_size} content bytes but only #{readable} were readable",
                severity: :error,
                record_index: record_index,
                record_number: record_number
              )
              break
            end

            @records << read_record(record_index, record_number, content)
            record_index += 1
          end
        ensure
          file.close
        end
      end

      def read_record(index, number, data)
        shape_type_code = data.bytesize >= 4 ? data[0, 4].unpack("V").first : nil
        record = MeasureRecord.new(self, index, number, shape_type_code)

        case shape_type_code
        when *POLYLINE_LIKE_TYPES
          read_polyline_like(record, data)
        when 1, 11, 21
          read_point(record, data)
        when 8, 18, 28
          read_multipoint(record, data)
        when 31
          record.add_issue(:multipatch_not_segment_indexed,
                           "Multipatch records are read as evidence but are not indexed as trajectory segments")
        else
          record.add_issue(:unsupported_shape_type,
                           "Shape type #{shape_type_code} has no measure segment parser",
                           severity: :error)
        end

        record
      end

      def read_polyline_like(record, data)
        if data.bytesize < 44
          record.add_issue(:malformed_record, "Polyline/polygon record is too short for its counts")
          return
        end

        num_parts, num_points = data[36, 8].unpack("VV")
        record.num_parts = num_parts
        record.num_points = num_points

        part_index_bytes = 4 * num_parts
        if num_parts.positive? && data.bytesize >= 44 + part_index_bytes
          record.part_starts.concat(data[44, part_index_bytes].unpack("V*"))
        elsif num_parts.positive?
          record.add_issue(:truncated_part_indexes, "Part index array is truncated")
        end

        position = 44 + part_index_bytes
        xy_values = read_doubles(data, position, num_points * 16)
        position += num_points * 16
        if xy_values.size < num_points * 2
          record.add_issue(:truncated_xy_array,
                           "XY array has #{xy_values.size} doubles but #{num_points * 2} expected")
        end

        z_values = nil
        if [13, 15].include?(record.shape_type_code)
          z_values, position = read_range_array(record, data, position, num_points, :z)
        end

        m_values = nil
        if M_SHAPE_TYPES.include?(record.shape_type_code)
          m_values, position = read_range_array(record, data, position, num_points, :m)
        end

        build_polyline_parts(record, num_points, xy_values, z_values, m_values)
      end

      def read_point(record, data)
        case record.shape_type_code
        when 11
          if data.bytesize < 36
            record.add_issue(:malformed_record, "PointZ record is truncated")
            return
          end
          x, y, z, m = data[4, 32].unpack("EEEE")
          vertex = new_vertex(record, 0, 0, 0, 0, x, y, z, m, true)
          record.add_part(MeasurePart.new(record, 0, 0, 1, [vertex], line_segments: false))
          record.z_section_present = true
          record.m_section_present = true
          record.m_array_complete = true
        when 21
          if data.bytesize < 28
            record.add_issue(:malformed_record, "PointM record is truncated")
            return
          end
          x, y, m = data[4, 24].unpack("EEE")
          vertex = new_vertex(record, 0, 0, 0, 0, x, y, nil, m, true)
          record.add_part(MeasurePart.new(record, 0, 0, 1, [vertex], line_segments: false))
          record.m_section_present = true
          record.m_array_complete = true
        else
          if data.bytesize < 20
            record.add_issue(:malformed_record, "Point record is truncated")
            return
          end
          x, y = data[4, 16].unpack("EE")
          vertex = new_vertex(record, 0, 0, 0, 0, x, y, nil, nil, false)
          record.add_part(MeasurePart.new(record, 0, 0, 1, [vertex], line_segments: false))
        end
      end

      def read_multipoint(record, data)
        if data.bytesize < 40
          record.add_issue(:malformed_record, "Multipoint record is too short")
          return
        end

        num_points = data[36, 4].unpack("V").first
        record.num_points = num_points
        position = 40
        xy_values = read_doubles(data, position, num_points * 16)
        position += num_points * 16

        z_values = nil
        if record.shape_type_code == 18
          z_values, position = read_range_array(record, data, position, num_points, :z)
        end

        m_values = nil
        if [18, 28].include?(record.shape_type_code)
          m_values, position = read_range_array(record, data, position, num_points, :m)
        end

        vertices = (0...num_points).map do |global_index|
          x = xy_values[global_index * 2] || 0.0
          y = xy_values[global_index * 2 + 1] || 0.0
          z = z_values ? z_values[global_index] : nil
          m = m_values ? m_values[global_index] : nil
          m_present = !m_values.nil? && global_index < m_values.size
          new_vertex(record, 0, global_index, global_index, global_index, x, y, z, m, m_present)
        end
        record.add_part(MeasurePart.new(record, 0, 0, num_points, vertices, line_segments: false))
      end

      def read_range_array(record, data, position, num_points, kind)
        remaining = data.bytesize - position
        label = kind == :z ? "Z" : "M"

        if remaining <= 0
          if kind == :m
            record.m_section_present = false
            record.add_issue(
              :missing_m_array,
              "Record #{record.index} (shape type #{record.shape_type_code}) has no M data area; " \
              "missing measures are evidence gaps, not zero"
            )
          else
            record.z_section_present = false
            record.add_issue(:missing_z_section, "Shape type #{record.shape_type_code} requires a Z section but none is present")
          end
          return [nil, position]
        end

        if remaining < 16
          if kind == :m
            record.m_section_present = true
            record.add_issue(:truncated_m_range, "M range header is truncated (#{remaining} bytes)")
          else
            record.z_section_present = true
            record.add_issue(:truncated_z_range, "Z range header is truncated (#{remaining} bytes)")
          end
          return [nil, data.bytesize]
        end

        min_value, max_value = data[position, 16].unpack("EE")
        position += 16
        if kind == :z
          record.z_section_present = true
          record.z_min = min_value
          record.z_max = max_value
        else
          record.m_section_present = true
          record.m_min = min_value
          record.m_max = max_value
        end

        available = [num_points, (data.bytesize - position) / 8].min
        values = read_doubles(data, position, available * 8)
        position += available * 8

        if available < num_points
          record.add_issue(
            kind == :z ? :truncated_z_array : :truncated_m_array,
            "#{label} array contains #{available} values but #{num_points} vertices were declared",
            vertex_index: available
          )
        elsif kind == :m
          record.m_array_complete = true
        end

        [values, position]
      end

      def read_doubles(data, position, byte_length)
        return [] if byte_length <= 0 || position >= data.bytesize
        data[position, byte_length].unpack("E*")
      end

      def build_polyline_parts(record, num_points, xy_values, z_values, m_values)
        ranges = part_ranges(record, record.part_starts, num_points)

        ranges.each_with_index do |(start_index, end_index), part_index|
          vertices = (start_index...end_index).map do |global_index|
            x = xy_values[global_index * 2] || 0.0
            y = xy_values[global_index * 2 + 1] || 0.0
            z = z_values&.[](global_index)
            m = m_values&.[](global_index)
            m_present = !m_values.nil? && global_index < m_values.size
            new_vertex(record, part_index, global_index - start_index,
                       global_index, global_index, x, y, z, m, m_present)
          end

          part = MeasurePart.new(record, part_index, start_index, end_index, vertices)
          record.add_part(part)

          vertices.each do |vertex|
            if vertex.invalid_m?(@nodata_limit, @invalid_m_values)
              record.add_issue(
                :invalid_m_value,
                "Vertex record=#{record.index} part=#{part_index} " \
                "vertex=#{vertex.index} stores no-data M=#{vertex.m.inspect}; " \
                "it must not be read as zero",
                severity: :warning,
                part_index: part_index,
                vertex_index: vertex.index
              )
            end
          end
        end
      end

      def part_ranges(record, part_starts, num_points)
        if part_starts.empty?
          if num_points.positive?
            record.add_issue(:missing_part_indexes,
                             "Record declares #{record.num_parts} parts but no index bytes were readable; " \
                             "treating all #{num_points} points as one part")
            return [[0, num_points]]
          end
          return []
        end

        ordered = part_starts == part_starts.sort &&
                  part_starts.first&.zero? &&
                  part_starts.all? { |start| start <= num_points }
        unless ordered
          record.add_issue(:invalid_part_indexes,
                           "Part indexes #{part_starts.inspect} do not form an ordered partition of #{num_points} points")
        end

        part_starts.each_with_index.map do |start, index|
          finish = index + 1 < part_starts.size ? part_starts[index + 1] : num_points
          start_clamped = [start, num_points].min
          finish_clamped = [[finish, start_clamped].max, num_points].min
          [start_clamped, finish_clamped]
        end
      end

      def new_vertex(record, part_index, local_index, global_index,
                     global_vertex_index, x, y, z, m, m_present)
        MeasureVertex.new(
          record.index, record.record_number, record.shape_type_code,
          part_index, local_index, global_vertex_index, x, y, z, m, m_present
        )
      end
    end

    # Backwards/alternative entry names for the evidence index.
    MeasureIndex = MeasureReader
    MeasureLocator = MeasureReader
    MeasureEvidenceReader = MeasureReader

    # Alternative result class names.
    MeasureLocation = MeasureMatch
    MeasureEvidenceVertex = MeasureVertex
    MeasureEvidenceSegment = MeasureSegment
    MeasureEvidenceRecord = MeasureRecord
  end
end
