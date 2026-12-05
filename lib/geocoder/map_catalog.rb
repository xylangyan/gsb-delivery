require 'geocoder/calculations'

module Geocoder
  # A map catalog combining position-fix references made by several work
  # groups. Each fix (an original sampling record) is registered once in a
  # point catalog and referenced by serial-number ranges; groups never hold
  # duplicated copies of the same physical fix. Coincident coordinates of two
  # distinct fixes still count as two points.
  #
  # Centers follow the same spherical 3-D unit-vector convention as
  # Geocoder::Calculations.geographic_center, but when the summed vector has no
  # determinable direction no default center is reported.
  module MapCatalog
    # Raised when an input fails a structural or coordinate validation.
    class CatalogError < ArgumentError; end

    # A single position fix (original sampling record).
    class Fix
      attr_reader :serial, :latitude, :longitude, :sample_id

      def initialize(serial, latitude, longitude, sample_id)
        unless latitude.is_a?(Numeric) && longitude.is_a?(Numeric)
          raise CatalogError,
            "coordinates must be numeric for fix #{serial.inspect}: " \
            "#{latitude.inspect}, #{longitude.inspect}"
        end
        @serial = serial
        @latitude = latitude.to_f
        @longitude = normalize_longitude(longitude.to_f)
        @sample_id = sample_id
        validate!
      end

      # [lat, lon] in degrees, longitude normalized to the half-open
      # interval [-180, 180).
      def coordinates
        [latitude, longitude]
      end

      private

      def validate!
        unless serial.is_a?(Integer) && serial >= 1
          raise CatalogError, "fix serial must be a positive integer: #{serial.inspect}"
        end
        unless latitude.finite? && latitude >= -90.0 && latitude <= 90.0
          raise CatalogError, "latitude out of range for fix #{serial}: #{latitude}"
        end
        unless longitude.finite? && longitude >= -180.0 && longitude < 180.0
          raise CatalogError, "longitude outside [-180, 180) for fix #{serial}: #{longitude}"
        end
        if sample_id.nil? || sample_id.to_s.empty?
          raise CatalogError, "missing stable sample id for fix #{serial}"
        end
      end

      def normalize_longitude(lon)
        return lon if lon >= -180.0 && lon < 180.0
        ((lon + 180.0) % 360.0) - 180.0
      end
    end

    # One reference registration: a closed serial range of fixes in the point
    # catalog. Ranges may overlap heavily across corrections or views; they
    # are stored as ranges and only expanded for small-list member requests.
    class ReferenceRange
      attr_reader :first_serial, :last_serial

      def initialize(first_serial, last_serial)
        unless first_serial.is_a?(Integer) && last_serial.is_a?(Integer) &&
               first_serial >= 1 && last_serial >= first_serial
          raise CatalogError,
            "invalid serial range: #{first_serial.inspect}..#{last_serial.inspect}"
        end
        @first_serial = first_serial
        @last_serial = last_serial
      end

      def cover?(serial)
        serial >= first_serial && serial <= last_serial
      end

      def serials
        (first_serial..last_serial).to_a
      end

      def ==(other)
        other.is_a?(ReferenceRange) &&
          first_serial == other.first_serial &&
          last_serial == other.last_serial
      end
      alias eql? ==

      def hash
        [first_serial, last_serial].hash
      end
    end

    # Result of a directed center query over a window of groups.
    Center = Struct.new(:latitude, :longitude, :point_count, :fix_serials,
                        :group_names, :vector_magnitude, keyword_init: true) do
      def undirected?
        false
      end

      def coordinates
        [latitude, longitude]
      end
    end

    # Returned in place of a Center when the summed unit vector has no
    # determinable direction (its magnitude is at or below the threshold).
    UndirectedCenter = Struct.new(:point_count, :fix_serials, :group_names,
                                  :vector_magnitude, keyword_init: true) do
      def undirected?
        true
      end
    end

    # Immutable snapshot of a center that was issued, so old versions remain
    # auditable after later corrections change the references.
    Issue = Struct.new(:version, :group_names, :undirected, :latitude,
                       :longitude, :point_count, :fix_serials,
                       :vector_magnitude, keyword_init: true) do
      def undirected?
        undirected
      end
    end

    # Outcome of re-checking a previously issued center against the current
    # catalog version.
    Recheck = Struct.new(:issue, :current, :same_members, :same_center,
                         keyword_init: true)

    class Catalog
      def initialize(fixes:, groups:, threshold: 1e-12)
        @fixes = {}
        @samples = {}
        @groups = {}
        @threshold = threshold.to_f
        @version = 1
        @issues = []
        @vectors = {}
        @range_bundles = {}
        load_fixes(fixes)
        load_groups(groups)
        validate_threshold!
      end

      attr_reader :threshold, :version, :issues

      # Apply a validated correction, bump the catalog version, then re-query
      # the given window (defaults to the last queried window).
      #
      # +add:+ and +remove:+ are +{ group_name => [ReferenceRange, ...] }+;
      # removal only drops a range previously registered for that group.
      def correct!(add: nil, remove: nil, groups: nil, threshold: nil)
        apply_correction(remove, :remove)
        apply_correction(add, :add)
        @threshold = threshold.to_f unless threshold.nil?
        validate_threshold!
        @version += 1
        clear_memo
        query(groups || @last_window || @groups.keys)
      end

      # Center for a single group or a merged window of several groups.
      # Fixes referenced by more than one group are counted once, by physical
      # sample; distinct fixes with identical coordinates both count.
      def query(group_names, threshold: nil)
        window = normalize_window(group_names)
        @last_window = window
        result = build_result(window, threshold.nil? ? @threshold : threshold.to_f)
        @issues << Issue.new(
          version: @version,
          group_names: window.dup,
          undirected: result.undirected?,
          latitude: result.undirected? ? nil : result.latitude,
          longitude: result.undirected? ? nil : result.longitude,
          point_count: result.point_count,
          fix_serials: result.fix_serials.dup,
          vector_magnitude: result.vector_magnitude
        )
        result
      end

      # Expand the references of a window into the concrete fix list. Only
      # used for small-list display and audits.
      def members(group_names)
        member_serials(normalize_window(group_names)).map { |serial| @fixes[serial] }
      end

      # Audit which sampling event participates in a window and through which
      # groups; a fix referenced by several groups stays visible as evidence
      # but the physical sample is counted only once.
      def evidence(group_names)
        window = normalize_window(group_names)
        member_serials(window).group_by do |serial|
          @samples[serial]
        end.transform_values do |serials|
          serials.flat_map do |serial|
            window.select { |name| covers?(name, serial) }
          end.uniq
        end
      end

      # Which groups currently hold at least one live reference to a fix.
      def groups_referencing(serial)
        @groups.keys.select { |name| covers?(name, serial) }
      end

      # Component sums of unit vectors for the fixes participating in a
      # window, deduplicated by physical sample. Merging always re-sums raw
      # per-fix vectors; normalized group centers are never fed back in as
      # source aggregates. Exposed for cross-checks against
      # Geocoder::Calculations.geographic_center.
      def component_sums(group_names = @groups.keys)
        merge_window(normalize_window(group_names)).first
      end

      # Re-check a previously issued center against the current references.
      def recheck(issue)
        current = build_result(issue.group_names, @threshold)
        same_members = issue.fix_serials == current.fix_serials
        same_center =
          if issue.undirected? || current.undirected?
            issue.undirected? == current.undirected?
          else
            issue.latitude == current.latitude && issue.longitude == current.longitude
          end
        Recheck.new(issue: issue, current: current,
                    same_members: same_members, same_center: same_center)
      end

      private

      def load_fixes(fixes)
        fixes.each do |attributes|
          fix = Fix.new(attributes[:serial], attributes[:latitude],
                        attributes[:longitude], attributes[:sample_id])
          if @fixes.key?(fix.serial)
            raise CatalogError, "duplicate fix serial: #{fix.serial}"
          end
          @fixes[fix.serial] = fix
          @samples[fix.serial] = fix.sample_id
        end
      end

      def load_groups(groups)
        groups.each do |name, ranges|
          @groups[name.to_s] = Array(ranges).map { |range| build_range(range) }
        end
      end

      def build_range(range)
        case range
        when ReferenceRange then existing = range
        when Range then existing = ReferenceRange.new(range.first, range.last)
        when Hash
          existing = ReferenceRange.new(range[:first_serial], range[:last_serial])
        else
          raise CatalogError, "unsupported reference range: #{range.inspect}"
        end
        existing.serials.each do |serial|
          unless @fixes.key?(serial)
            raise CatalogError, "range references unknown fix serial: #{serial}"
          end
        end
        existing
      end

      def validate_threshold!
        unless @threshold >= 0.0 && @threshold.finite?
          raise CatalogError, "threshold must be a finite non-negative number: #{@threshold}"
        end
      end

      def apply_correction(change, kind)
        return if change.nil?
        change.each do |name, ranges|
          name = name.to_s
          raise CatalogError, "unknown group: #{name}" unless @groups.key?(name)
          Array(ranges).each do |raw|
            range = build_range(raw)
            if kind == :add
              @groups[name] << range unless @groups[name].any? { |r| same_range?(r, range) }
            else
              before = @groups[name].size
              @groups[name].delete_if { |r| same_range?(r, range) }
              if @groups[name].size == before
                raise CatalogError, "no matching reference to remove for group #{name}"
              end
            end
          end
        end
      end

      def same_range?(range, other)
        range.first_serial == other.first_serial &&
          range.last_serial == other.last_serial
      end

      def clear_memo
        @vectors.clear
        @range_bundles.clear
      end

      def normalize_window(group_names)
        window = Array(group_names).map(&:to_s)
        raise CatalogError, "group window must not be empty" if window.empty?
        unknown = window.reject { |name| @groups.key?(name) }
        raise CatalogError, "unknown group(s): #{unknown.join(', ')}" unless unknown.empty?
        window
      end

      def covers?(group_name, serial)
        @groups[group_name].any? { |range| range.cover?(serial) }
      end

      def unit_vector(serial)
        @vectors[serial] ||= begin
          lat, lon = Geocoder::Calculations.to_radians(@fixes[serial].coordinates)
          [
            Math.cos(lat) * Math.cos(lon),
            Math.cos(lat) * Math.sin(lon),
            Math.sin(lat)
          ]
        end
      end

      # Per-range aggregate, memoized so local corrections or new views never
      # re-expand a stable range to merge a center.
      def range_bundle(range)
        @range_bundles[range] ||= {
          serials: range.serials,
          vectors: range.serials.map { |serial| unit_vector(serial) }
        }
      end

      # Walk the window's ranges once, resolving only actual overlaps against
      # the seen-sample set. Returns the component sums and the deduplicated
      # member serials (kept as an audit record, not flattened references).
      def merge_window(window)
        sums = [0.0, 0.0, 0.0]
        seen_samples = {}
        members = []
        window.each do |name|
          @groups[name].each do |range|
            bundle = range_bundle(range)
            bundle[:serials].each_with_index do |serial, index|
              sample_id = @samples[serial]
              next if seen_samples.key?(sample_id)
              seen_samples[sample_id] = true
              members << serial
              vector = bundle[:vectors][index]
              sums[0] += vector[0]
              sums[1] += vector[1]
              sums[2] += vector[2]
            end
          end
        end
        [sums, members]
      end

      def member_serials(window)
        merge_window(window).last
      end

      def build_result(window, limit)
        sums, members = merge_window(window)
        magnitude = Math.sqrt(sums.sum { |component| component**2 })
        if magnitude <= limit
          UndirectedCenter.new(
            point_count: members.size,
            fix_serials: members,
            group_names: window,
            vector_magnitude: magnitude
          )
        else
          lat, lon = center_from_sums(sums, members.size)
          Center.new(
            latitude: lat,
            longitude: lon,
            point_count: members.size,
            fix_serials: members,
            group_names: window,
            vector_magnitude: magnitude
          )
        end
      end

      # Identical conversion to Geocoder::Calculations.geographic_center:
      # average the summed unit-vector components and convert back.
      def center_from_sums(sums, count)
        xa, ya, za = sums.map { |component| component / count.to_f }
        lon = Geocoder::Calculations.to_degrees(Math.atan2(ya, xa))
        hyp = Math.sqrt(xa**2 + ya**2)
        lat = Geocoder::Calculations.to_degrees(Math.atan2(za, hyp))
        [lat, normalize_longitude(lon)]
      end

      # Keep displayed longitudes inside the half-open interval [-180, 180).
      def normalize_longitude(lon)
        return -180.0 if lon == 180.0
        lon
      end
    end
  end
end
