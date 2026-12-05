# frozen_string_literal: true

require_relative "../../batch_loader"
require_relative "./versioned_description_store"

class BatchLoader
  module Lens
    class VersionStitchError < StandardError; end

    class DescriptionLoader
      Row = Struct.new(:source, :version, :key, :found, :value, :ticket_id, keyword_init: true) do
        def found?
          found
        end
      end

      Resolution = Struct.new(:value, :source, :version, :ticket_ids, :batch_id, keyword_init: true) do
        def initialize(...)
          super
          freeze
        end

        def dedicated?
          source == :dedicated
        end

        def default?
          source == :default
        end
      end

      class DescriptionProxy < BatchLoader::ExecutorProxy
        attr_reader :station, :batch_id, :row_cache, :result_cache, :lazies, :flush_count

        def initialize(loader:, station:, batch_id:)
          @loader = loader
          @station = station
          @batch_id = batch_id
          @row_cache = {}
          @result_cache = {}
          @lazies = {}
          @flush_count = 0
          batch_block = proc do |items, batch_loader, _args|
            @flush_count += 1
            items.each do |item|
              batch_loader.call(item, @loader.fetch_from_store(self, item))
            end
          end
          super(nil, [station, batch_id], &batch_block)
        end

        def register(item)
          return lazies[item] if lazies.key?(item)

          lazy = BatchLoader.new(item: item, executor_proxy: self).batch(key: object_id, &block)
          lazies[item] = lazy
        end

        def sync_item(item)
          lazies[item].__sync
        end
      end

      def initialize(store, logger: nil)
        @store = store
        @logger = logger
        @proxies = {}
        @proxy_mutex = Mutex.new
        @read_log = []
        @log_mutex = Mutex.new
      end

      def new_batch_id
        @store.next_batch_id
      end

      def active_handle(station:, lens:, batch_id:)
        DescriptionHandle.new(kind: :active, station: station, lens: lens, batch_id: batch_id, loader: self)
      end

      def snapshot_handle(station:, lens:, version:, batch_id:)
        DescriptionHandle.new(kind: :snapshot, station: station, lens: lens, batch_id: batch_id,
                              loader: self, version: version)
      end

      def hand_over(station:, lenses:, batch_id:, snapshot_version:)
        lenses.each_with_object({}) do |lens, memo|
          memo[lens] = {
            snapshot: snapshot_handle(station: station, lens: lens, version: snapshot_version, batch_id: batch_id),
            active: active_handle(station: station, lens: lens, batch_id: batch_id)
          }
        end
      end

      def resolve(kind:, station:, lens:, batch_id:, version: nil)
        proxy = proxy_for(station, batch_id)
        effective_version = version || @store.current_version_number
        resolve_at(proxy, station, lens, effective_version)
      end

      def sync_all(handles)
        handles.group_by { |handle| [handle.station, handle.batch_id] }.flat_map do |(station, batch_id), group|
          proxy = proxy_for(station, batch_id)
          pinned = group.map { |handle| [handle, handle.pinned_version || @store.current_version_number] }

          dedicated_items = pinned.filter_map do |handle, effective_version|
            prepare_row(proxy, :dedicated, effective_version, [station, handle.lens])
          end
          flush(proxy, dedicated_items)

          default_items = pinned.filter_map do |handle, effective_version|
            dedicated = row_for(proxy, :dedicated, effective_version, [station, handle.lens])
            next if dedicated.found?

            prepare_row(proxy, :default, effective_version, station)
          end
          flush(proxy, default_items)

          pinned.map do |handle, effective_version|
            resolve_at(proxy, station, handle.lens, effective_version)
          end
        end
      end

      def read_log
        @log_mutex.synchronize { @read_log.dup }
      end

      def flush_count(station:, batch_id:)
        proxy = @proxies[[station, batch_id]]
        proxy ? proxy.flush_count : 0
      end

      def fetch_from_store(proxy, item)
        source, version, key = item
        fetch = if source == :dedicated
                  station, lens = key
                  @store.fetch_dedicated(version: version, station: station, lens: lens, batch_id: proxy.batch_id)
                else
                  @store.fetch_default(version: version, station: key, batch_id: proxy.batch_id)
                end

        log_read(proxy, source, version, key, fetch)
        Row.new(
          source: source,
          version: version,
          key: key,
          found: fetch.found?,
          value: fetch.found? ? fetch.value : nil,
          ticket_id: fetch.ticket_id
        )
      end

      private

      def proxy_for(station, batch_id)
        @proxy_mutex.synchronize do
          @proxies[[station, batch_id]] ||=
            DescriptionProxy.new(loader: self, station: station, batch_id: batch_id)
        end
      end

      def resolve_at(proxy, station, lens, version)
        result_key = [version, lens]
        return proxy.result_cache[result_key] if proxy.result_cache.key?(result_key)

        dedicated = read_row(proxy, :dedicated, version, [station, lens])
        if dedicated.found?
          return store_resolution(proxy, result_key, dedicated.value, :dedicated, version, [dedicated.ticket_id])
        end

        default_row = read_row(proxy, :default, version, station)
        guard_against_stitch!(version, dedicated.ticket_id)
        if default_row.found?
          store_resolution(proxy, result_key, default_row.value, :default, version,
                           [dedicated.ticket_id, default_row.ticket_id])
        else
          store_resolution(proxy, result_key, nil, :none, version,
                           [dedicated.ticket_id, default_row.ticket_id])
        end
      end

      def store_resolution(proxy, result_key, value, source, version, ticket_ids)
        resolution = Resolution.new(
          value: value,
          source: source,
          version: version,
          ticket_ids: ticket_ids.freeze,
          batch_id: proxy.batch_id
        )
        proxy.result_cache[result_key] = resolution
      end

      def guard_against_stitch!(version, dedicated_ticket_id)
        ticket = @store.ticket(dedicated_ticket_id)
        return if ticket.version == version

        raise VersionStitchError,
              "cannot stitch a v#{ticket.version} dedicated miss with a v#{version} default; " \
              "issue a v#{version} dedicated query first"
      end

      def read_row(proxy, source, version, key)
        cache_key = [source, version, key]
        return proxy.row_cache[cache_key] if proxy.row_cache.key?(cache_key)

        item = prepare_row(proxy, source, version, key)
        flush(proxy, [item]) if item
        proxy.row_cache.fetch(cache_key)
      end

      def prepare_row(proxy, source, version, key)
        cache_key = [source, version, key]
        return nil if proxy.row_cache.key?(cache_key)

        reused = reusable_row(proxy, source, version, key)
        if reused
          proxy.row_cache[cache_key] = reused
          return nil
        end

        item = [source, version, key]
        proxy.register(item)
        item
      end

      def flush(proxy, items)
        items.uniq.each do |item|
          row = proxy.sync_item(item)
          proxy.row_cache[[item[0], item[1], item[2]]] = row
        end
      end

      def row_for(proxy, source, version, key)
        proxy.row_cache.fetch([source, version, key])
      end

      def reusable_row(proxy, source, version, key)
        newest = proxy.row_cache.values.select do |row|
          row.found? && row.source == source && row.key == key && row.version < version
        end.max_by(&:version)
        return nil unless newest

        changed = ((newest.version + 1)..version).any? do |number|
          manifest = @store.changes_for(number)
          changes = source == :dedicated ? manifest.dedicated : manifest.defaults
          changes.any? { |change| change.key == key }
        end
        changed ? nil : newest
      end

      def log_read(proxy, source, version, key, fetch)
        entry = {
          batch_id: proxy.batch_id,
          source: source,
          version: version,
          key: key,
          found: fetch.found?,
          ticket_id: fetch.ticket_id
        }
        @logger&.info(entry)
        @log_mutex.synchronize { @read_log << entry.freeze }
      end
    end

    class DescriptionHandle
      attr_reader :station, :lens, :batch_id

      def initialize(kind:, station:, lens:, batch_id:, loader:, version: nil)
        @kind = kind
        @station = station
        @lens = lens
        @batch_id = batch_id
        @loader = loader
        @version = version
      end

      def sync
        @loader.resolve(kind: @kind, station: @station, lens: @lens, batch_id: @batch_id, version: @version)
      end
      alias description sync

      def value
        sync.value
      end

      def provenance
        sync
      end

      def snapshot?
        @kind == :snapshot
      end

      def active?
        @kind == :active
      end

      def pinned_version
        @version
      end

      def inspect
        "#<BatchLoader::Lens::DescriptionHandle #{@kind} station=#{@station.inspect} lens=#{@lens.inspect}>"
      end
    end
  end
end
