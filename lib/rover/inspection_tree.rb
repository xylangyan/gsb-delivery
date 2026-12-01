module Rover
  # Hierarchical, window-aware summary of inspection (alarm) data.
  #
  # Groups rows by region, station, and alert type, and counts the distinct
  # devices that actually raised an alarm. A device moved between stations can
  # contribute to two stations while still being counted once in its region.
  #
  # The tree stores row indexes only: expanding a node materializes a data
  # frame on demand instead of copying the whole source table.
  class InspectionTree
    class Node
      attr_reader :level, :path, :row_indexes, :children
      attr_accessor :measure, :occurrences, :representative_index, :station_sum

      def initialize(level, path)
        @level = level
        @path = path
        @row_indexes = []
        @children = {}
        @measure = 0
        @occurrences = 0
        @representative_index = nil
        @station_sum = nil
      end

      def key
        @path.last
      end

      def add_row(index)
        @row_indexes << index
      end

      def unique_row_indexes
        @row_indexes.uniq
      end

      def finalize!
        @path.freeze
        @row_indexes.freeze
        @children.freeze
        freeze
      end
    end

    LEVELS = [:region, :station, :device, :alert].freeze

    def initialize(df, region:, station:, alert_type:, device:, record_id:,
                   effective_start: nil, effective_end: nil, window: nil,
                   closed: :both, filter: nil)
      @df = df
      @columns = {
        region: region.to_s,
        station: station.to_s,
        alert_type: alert_type.to_s,
        device: device.to_s,
        record_id: record_id.to_s
      }
      @start_col = effective_start && effective_start.to_s
      @end_col = effective_end && effective_end.to_s
      @closed = closed
      check_columns
      check_closed

      @window_start, @window_end = parse_window(window)
      if (@window_start || @window_end) && @start_col.nil?
        raise ArgumentError, "effective_start column is required when window is given"
      end
      @participating = resolve_filter(filter)
      @participating_lookup = @participating && @participating.to_h { |index| [index, true] }

      # share the underlying vectors; only indexes are copied while building
      @snapshot = DataFrame.new(df)
      @regions = {}
      @region_devices = Hash.new { |hash, key| hash[key] = {} }

      build
      freeze
    end

    # Traversal

    def regions
      @regions.values
    end

    def region(key)
      @regions.fetch(key)
    end

    def stations(region_node)
      check_node!(region_node, :region)
      region_node.children.values
    end

    def station(region_node, key)
      check_node!(region_node, :region)
      region_node.children.fetch(key)
    end

    def devices(station_node)
      check_node!(station_node, :station)
      station_node.children.values
    end

    def device(station_node, key)
      check_node!(station_node, :station)
      station_node.children.fetch(key)
    end

    def alerts(device_node)
      check_node!(device_node, :device)
      device_node.children.values
    end

    def alert(device_node, alert_type, record_id)
      check_node!(device_node, :device)
      device_node.children.fetch([alert_type, record_id])
    end

    # On-demand expansion. Only the rows participating in this view are
    # materialized; the source table and the rest of the tree are not copied.
    def rows_for(node)
      @snapshot[node.unique_row_indexes.sort]
    end

    def representative_row(node)
      @snapshot[[node.representative_index]]
    end

    # Devices counted at more than one station within a region, which is why
    # the station counts add up to more than the region total.
    def cross_station_devices(region_node)
      check_node!(region_node, :region)
      seen = Hash.new { |hash, key| hash[key] = [] }
      region_node.children.each do |station_key, station_node|
        station_node.children.each_key do |device_key|
          seen[device_key] << station_key
        end
      end
      seen.select { |_, station_keys| station_keys.size > 1 }
    end

    # Rollup as a plain data frame: one region row, one row per station, and
    # one row per station/alert type combination.
    def rollup
      rows = []
      @regions.each do |region_key, region_node|
        rows << rollup_row(region_node, region_key, nil, nil)
        region_node.children.each do |station_key, station_node|
          rows << rollup_row(station_node, region_key, station_key, nil)
          alert_rollup_rows(station_node, region_key, station_key, rows)
        end
      end
      DataFrame.new(rows)
    end

    def inspect
      "#<Rover::InspectionTree regions=#{@regions.size} window=#{window_inspect}>"
    end
    alias_method :to_s, :inspect

    private

    def build
      each_participating_row do |row, index|
        next unless covered_by_window?(row)

        region_key = row[@columns[:region]]
        station_key = row[@columns[:station]]
        device_key = row[@columns[:device]]
        alert_key = row[@columns[:alert_type]]
        record_key = row[@columns[:record_id]]

        region_node = (@regions[region_key] ||= Node.new(:region, [region_key]))
        region_node.add_row(index)
        @region_devices[region_key][device_key] = true

        station_node = (region_node.children[station_key] ||= Node.new(:station, [region_key, station_key]))
        station_node.add_row(index)

        device_node = (station_node.children[device_key] ||= Node.new(:device, [region_key, station_key, device_key]))
        device_node.add_row(index)

        alert_node = (device_node.children[[alert_key, record_key]] ||=
          Node.new(:alert, [region_key, station_key, device_key, alert_key, record_key]))
        alert_node.add_row(index)
      end

      finalize
    end

    def finalize
      @regions.each do |region_key, region_node|
        region_node.measure = @region_devices[region_key].size
        region_node.representative_index = region_node.unique_row_indexes.min
        region_node.station_sum = 0

        region_node.children.each_value do |station_node|
          station_node.measure = station_node.children.size
          region_node.station_sum += station_node.measure
          station_node.representative_index = station_node.unique_row_indexes.min

          station_node.children.each_value do |device_node|
            device_node.measure = device_node.children.size
            device_node.representative_index = device_node.unique_row_indexes.min

            device_node.children.each_value do |alert_node|
              alert_node.measure = 1
              alert_node.occurrences = alert_node.row_indexes.size
              alert_node.representative_index = alert_node.unique_row_indexes.min
              alert_node.finalize!
            end
            device_node.finalize!
          end
          station_node.finalize!
        end
        region_node.finalize!
      end
    end

    def each_participating_row
      @df.each_row.with_index do |row, index|
        yield row, index if @participating_lookup.nil? || @participating_lookup.key?(index)
      end
    end

    def covered_by_window?(row)
      return true if @window_start.nil? && @window_end.nil?
      return true if @start_col.nil?

      start_val = row[@start_col]
      end_val = @end_col ? row[@end_col] : nil
      return true if start_val.nil? && end_val.nil?

      if end_val && @window_start
        return false if compare_values(end_val, @window_start) < left_bound_delta
      end

      if start_val && @window_end
        return false if compare_values(start_val, @window_end) > right_bound_delta
      end

      true
    end

    # keep when effective_end is on/after the window start
    # left included (closed :both/:left): fail only when end < start
    # left excluded: fail once end <= start
    def left_bound_delta
      (@closed == :both || @closed == :left) ? 0 : 1
    end

    # keep when effective_start is on/before the window end
    # right included (closed :both/:right): fail only when start > end
    # right excluded: fail once start >= end
    def right_bound_delta
      (@closed == :both || @closed == :right) ? 0 : -1
    end

    def compare_values(a, b)
      result = a <=> b
      if result.nil?
        raise ArgumentError, "Cannot compare #{a.inspect} (#{a.class}) with #{b.inspect} (#{b.class})"
      end
      result
    end

    def parse_window(window)
      return [nil, nil] if window.nil?

      if window.is_a?(Range)
        @closed = :left if window.exclude_end?
        [window.first, window.last]
      elsif window.is_a?(Array) && window.size == 2
        window
      else
        raise ArgumentError, "Window must be a Range or a [start, end] pair"
      end
    end

    def resolve_filter(filter)
      return nil if filter.nil?

      values = filter.is_a?(Vector) ? filter.to_a : filter
      unless values.is_a?(Array)
        raise ArgumentError, "Filter must be a boolean vector or an array of row indexes"
      end

      if values.all? { |value| value == true || value == false }
        unless values.size == @df.size
          raise ArgumentError, "Filter size (#{values.size}) must match data frame size (#{@df.size})"
        end

        indexes = []
        values.each_with_index { |value, index| indexes << index if value }
        indexes
      elsif values.all?(Integer)
        if values.any? { |index| index < 0 || index >= @df.size }
          raise ArgumentError, "Filter contains an index outside the data frame"
        end

        values.uniq.sort
      else
        raise ArgumentError, "Filter must be a boolean vector or an array of row indexes"
      end
    end

    def rollup_row(node, region_key, station_key, alert_type)
      {
        "level" => node.level.to_s,
        "region" => region_key,
        "station" => station_key,
        "alert_type" => alert_type,
        "device_count" => node.measure,
        "alert_signature_count" => signature_count(node),
        "station_device_sum" => node.level == :region ? node.station_sum : nil,
        "representative_record_id" => record_id_at(node.representative_index),
        "representative_index" => node.representative_index
      }
    end

    def alert_rollup_rows(station_node, region_key, station_key, rows)
      alert_types = station_node.children.values.flat_map { |device_node| device_node.children.keys.map(&:first) }.uniq

      alert_types.each do |alert_type|
        device_count = 0
        signature_count = 0
        representative_index = nil

        station_node.children.each_value do |device_node|
          matching = device_node.children.select { |key, _| key[0] == alert_type }
          next if matching.empty?

          device_count += 1
          signature_count += matching.size
          representative_index ||= matching.values.map(&:representative_index).min
        end

        rows << {
          "level" => "alert_type",
          "region" => region_key,
          "station" => station_key,
          "alert_type" => alert_type,
          "device_count" => device_count,
          "alert_signature_count" => signature_count,
          "station_device_sum" => nil,
          "representative_record_id" => record_id_at(representative_index),
          "representative_index" => representative_index
        }
      end
    end

    def signature_count(node)
      case node.level
      when :region
        node.children.values.sum { |station_node| signature_count(station_node) }
      when :station
        node.children.values.sum { |device_node| device_node.children.size }
      when :device
        node.children.size
      else
        1
      end
    end

    def record_id_at(index)
      return nil if index.nil?
      @snapshot[@columns[:record_id]][index]
    end

    def check_columns
      missing = (@columns.values + [@start_col, @end_col].compact).reject { |name| @df.include?(name) }
      raise ArgumentError, "Missing keys: #{missing.join(", ")}" if missing.any?
    end

    def check_closed
      unless [:both, :left, :right, :neither].include?(@closed)
        raise ArgumentError, "closed must be one of: both, left, right, neither"
      end
    end

    def check_node!(node, level)
      raise ArgumentError, "Expected a #{level} node" unless node.is_a?(Node) && node.level == level
    end

    def window_inspect
      if @window_start.nil? && @window_end.nil?
        "nil"
      else
        "[#{@window_start.inspect}, #{@window_end.inspect}]"
      end
    end
  end
end
