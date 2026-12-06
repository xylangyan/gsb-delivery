class Rollup
  module Utils
    DATE_INTERVALS = %w(day week month quarter year)

    class << self
      def time_sql(interval)
        if date_interval?(interval)
          if postgresql?
            "rollups.time::date"
          elsif sqlite?
            "date(rollups.time)"
          else
            "CAST(rollups.time AS date)"
          end
        else
          :time
        end
      end

      def date_interval?(interval)
        DATE_INTERVALS.include?(interval.to_s)
      end

      def dimensions_supported?
        unless defined?(@dimensions_supported)
          @dimensions_supported =
            Rollup.column_names.include?("dimensions") &&
            (postgresql? || sqlite_json?)
        end
        @dimensions_supported
      end

      def check_dimensions
        raise "Dimensions not supported" unless dimensions_supported?
      end

      # SQLite's ->> returns JSON scalars with their native storage class
      # (a JSON integer comes back as an integer, so `->> 'k' = '1'` misses
      # `1`). Casting to TEXT reproduces the text comparison semantics of
      # PostgreSQL's ->>, where every extracted value is text.
      def dimension_text_sql
        sqlite? ? "CAST(dimensions ->> ? AS TEXT)" : "dimensions ->> ?"
      end

      def dimension_null_sql
        "#{dimension_text_sql} IS NULL"
      end

      def dimension_eq_sql
        "#{dimension_text_sql} = ?"
      end

      def dimension_in_sql
        "#{dimension_text_sql} IN (?)"
      end

      def sqlite_json?
        return false unless sqlite?
        return @sqlite_json if defined?(@sqlite_json)
        @sqlite_json =
          begin
            version = Rollup.connection.select_value("select sqlite_version()").to_s
            sqlite_version_at_least?(version, 3, 38, 0)
          rescue StandardError
            false
          end
      end

      def sqlite_version_at_least?(version, *minimum)
        current = version.split(".").map(&:to_i)
        minimum.each_with_index do |minimum_part, index|
          current_part = current[index] || 0
          return true if current_part > minimum_part
          return false if current_part < minimum_part
        end
        true
      end

      def adapter_name
        Rollup.connection_db_config.adapter.to_s
      end

      def postgresql?
        adapter_name =~ /postg/i
      end

      def mysql?
        adapter_name =~ /mysql|trilogy/i
      end

      def sqlite?
        adapter_name =~ /sqlite/i
      end

      def make_series(result, interval)
        series = {}
        if Utils.date_interval?(interval)
          result.each do |row|
            series[row[0].to_date] = row[1]
          end
        else
          time_zone = Rollup.time_zone
          if result.any? && result[0][0].is_a?(Time)
            result.each do |row|
              series[row[0].in_time_zone(time_zone)] = row[1]
            end
          else
            utc = ActiveSupport::TimeZone["Etc/UTC"]
            result.each do |row|
              # row can be time or string
              series[utc.parse(row[0]).in_time_zone(time_zone)] = row[1]
            end
          end
        end
        series
      end
    end
  end
end
