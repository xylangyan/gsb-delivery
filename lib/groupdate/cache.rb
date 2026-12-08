module Groupdate
  # A small, bounded cache for repeated groupdate aggregations.
  #
  # The cache is opt-in and invalidates as a whole whenever ActiveRecord
  # reports a write. Keeping invalidation coarse avoids returning stale
  # aggregates when a single time period is corrected.
  module Cache
    DEFAULT_MAX_BYTES = 64 * 1024 * 1024

    class << self
      attr_writer :enabled, :max_bytes

      def enabled?
        !!@enabled
      end

      def max_bytes
        @max_bytes || DEFAULT_MAX_BYTES
      end

      def fetch(key)
        return yield unless enabled?

        generation = self.generation
        cache_key = [generation, key]
        synchronize do
          entry = store[cache_key]
          if entry
            touch(cache_key)
            begin
              return Marshal.load(entry[:data])
            rescue TypeError
              store.delete(cache_key)
            end
          end
        end

        value = yield
        synchronize { write(cache_key, value) }
        value
      end

      def key_for(relation, operation, column_name)
        [
          relation.to_sql,
          operation.to_s,
          column_name,
          relation.groupdate_values.map do |gv|
            [gv.period, gv.day_start, gv.week_start, gv.n_seconds, key_options(gv.options)]
          end
        ]
      end

      def clear
        synchronize do
          @store = {}
          @bytes = 0
          @generation = generation + 1
        end
      end

      def generation
        @generation ||= 0
      end

      def bytes
        @bytes ||= 0
      end

      private

      def synchronize(&block)
        mutex.synchronize(&block)
      end

      def mutex
        @mutex ||= Mutex.new
      end

      def key_options(options)
        if options[:range].is_a?(Range)
          options.merge(range: [options[:range].begin, options[:range].end, options[:range].exclude_end?])
        else
          options
        end
      end

      def store
        @store ||= {}
      end

      def touch(key)
        store[key] = store.delete(key)
      end

      def write(key, value)
        data = Marshal.dump(value)
        size = data.bytesize + key.inspect.bytesize
        return if size > max_bytes

        @bytes ||= 0
        while @bytes + size > max_bytes && store.any?
          _old_key, old_entry = store.shift
          @bytes -= old_entry[:size]
        end

        store[key] = {data: data, size: size}
        @bytes += size
      rescue TypeError
        nil
      end
    end

    clear
  end
end
