# frozen_string_literal: true

require_relative "./executor"

class BatchLoader
  class Trace
    FOUND = :found
    NOT_FOUND = :not_found
    LIMIT_REACHED = :limit_reached
    CYCLE = :cycle

    class Lookup < String
      attr_reader :site, :version, :device

      def initialize(site, version, device)
        @site = site
        @version = version
        @device = device
        super(device.to_s)
      end

      alias_method :value, :device
      alias_method :id, :device
      alias_method :number, :device

      def ==(other)
        other == to_s
      end

      def eql?(other)
        self == other
      end

      def hash
        to_s.hash
      end

      def inspect
        "#<BatchLoader::Trace::Lookup site=#{site.inspect} version=#{version.inspect} device=#{device.inspect}>"
      end
    end

    Step = Struct.new(:site, :version, :device) do
      def to_s
        device.to_s
      end

      def inspect
        "#<BatchLoader::Trace::Step site=#{site.inspect} version=#{version.inspect} device=#{device.inspect}>"
      end
    end

    Result = Struct.new(:status, :value, :path, :site, :version, :steps) do
      def found?
        status == FOUND
      end
      alias_method :hit?, :found?

      def not_found?
        status == NOT_FOUND
      end
      alias_method :missing?, :not_found?

      def limit_reached?
        status == LIMIT_REACHED
      end
      alias_method :exhausted?, :limit_reached?

      def cycle?
        status == CYCLE
      end
      alias_method :loop?, :cycle?

      def calibration
        value
      end
      alias_method :final_value, :calibration
      alias_method :result, :calibration

      def record
        value
      end

      def device
        last = path.last
        last.respond_to?(:device) ? last.device : last
      end
      alias_method :last_device, :device

      def hops
        path.length - 1
      end

      def devices
        path
      end
      alias_method :visited, :devices
    end

    class Request
      attr_reader :site, :version, :device, :max_hops

      def initialize(site, version, device, max_hops)
        @site = site
        @version = version
        @device = device
        @max_hops = max_hops
      end
    end

    TraceBatches = Module.new do
      def self.with(requests, &reader)
        traces = requests.map do |request|
          case request
          when Trace
            request
          when Request
            Trace.new(
              site: request.site,
              version: request.version,
              device: request.device,
              max_hops: request.max_hops,
              &reader
            )
          when Hash
            Trace.new(
              site: request.fetch(:site),
              version: request.fetch(:version),
              device: request.fetch(:device),
              max_hops: request.fetch(:max_hops),
              &reader
            )
          else
            raise ArgumentError, "Expected a BatchLoader::Trace or request options"
          end
        end

        traces.each(&:register)
        traces.map(&:resolve)
      end
    end

    def self.for(site:, version:, device:, max_hops:, &reader)
      new(site: site, version: version, device: device, max_hops: max_hops, &reader)
    end
    class << self
      alias_method :trace, :for
    end

    def self.batch(site:, version:, devices:, max_hops:, &reader)
      requests = Array(devices).map { |device| Request.new(site, version, device, max_hops) }
      traces = TraceBatches.with(requests, &reader)
      traces.length == 1 ? traces.first : traces
    end

    def initialize(site:, version:, device:, max_hops:, &reader)
      raise ArgumentError, "Please provide a reader block" unless reader
      unless max_hops.is_a?(Integer) && max_hops >= 0
        raise ArgumentError, "max_hops must be a non-negative Integer"
      end

      @request = Request.new(site, version, device, max_hops)
      @reader = reader
      register
    end

    def register
      __executor_proxy.add(request: @request)
      self
    end

    def resolve
      __executor_proxy.loaded_value(request: @request)
    end
    alias_method :sync, :resolve

    private

    def __executor_proxy
      @__executor_proxy ||= TraceExecutorProxy.new(&@reader)
    end

    class TraceExecutorProxy
      def initialize(&reader)
        @reader = reader
        @executor = BatchLoader::Executor.ensure_current
        @reader_key = reader.source_location || reader.object_id
      end

      def add(request:)
        pending << request
      end

      def loaded_value(request:)
        unless loaded.key?(request)
          __ensure_traced(request)
        end
        loaded[request]
      end

      def __ensure_traced(request_to_process = nil)
        requests = pending.to_a
        pending.clear
        if requests.empty?
          return unless request_to_process
          requests = [request_to_process]
        end

        state = requests.each_with_object({}) do |request, memo|
          memo[request] = {
            path: [Lookup.new(request.site, request.version, request.device)],
            visited: [request.device],
            steps: [Step.new(request.site, request.version, request.device)],
            hops: 0
          }
        end
        results = {}
        entries_by_key = {}

        begin
          loop do
            groups = __groups_for(requests, results, state)

            groups.each_value do |group|
              batch_key = [group.site, group.version]
              entries = entries_by_key[batch_key] ||= {}
              fresh = group.items.reject { |lookup| entries.key?(lookup.device) }
              next if fresh.empty?

              response = __call_reader(group.site, group.version, fresh)
              __entries_from_response(group, response).each do |device, entry|
                entries[__device_value(device)] = entry
              end
            end

            advanced = false
            requests.each do |request|
              next if results.key?(request)

              request_state = state[request]
              current = request_state[:visited].last
              entry = entries_by_key.dig([request.site, request.version], current)

              unless entry
                results[request] = __result(request, request_state, NOT_FOUND)
                next
              end

              if entry.calibration?
                results[request] = __result(request, request_state, FOUND, entry.calibration)
                next
              end

              next_device = entry.next_device
              if next_device.nil?
                results[request] = __result(request, request_state, NOT_FOUND)
              elsif request_state[:hops] >= request.max_hops
                results[request] = __result(request, request_state, LIMIT_REACHED)
              elsif __already_visited?(request_state, next_device)
                results[request] = __result(request, request_state, CYCLE)
              else
                request_state[:visited] << next_device
                request_state[:path] << Lookup.new(request.site, request.version, next_device)
                request_state[:steps] << Step.new(request.site, request.version, next_device)
                request_state[:hops] += 1
                advanced = true
              end
            end

            break unless advanced
          end
        rescue StandardError
          requests.each { |request| pending << request unless results.key?(request) }
          raise
        end

        results.each { |request, result| loaded[request] = result }
      end

      def __call_reader(site, version, devices)
        batch = ReaderBatch.new(site, version, devices)

        case @reader.arity
        when 0
          @reader.call
        when 1
          @reader.call(batch)
        when 2
          @reader.call(devices, site)
        when 3
          @reader.call(devices, site, version)
        else
          @reader.call(devices, site, version, batch)
        end
      end

      def __groups_for(requests, results, state)
        groups = {}

        requests.each do |request|
          next if results.key?(request)

          current = state[request][:visited].last
          key = [request.site, request.version]
          group = groups[key] ||= ReaderGroup.new(request.site, request.version)
          unless group.items.include?(current)
            group.items << Lookup.new(request.site, request.version, current)
          end
        end

        groups
      end

      def __entries_from_response(group, response)
        entries = {}

        if response.is_a?(Array)
          response.each { |item| __record_entry(entries, item) }
        elsif response.is_a?(Hash)
          response.each { |device, item| __record_entry(entries, item, device) }
        end

        entries
      end

      def __record_entry(entries, item, device = nil)
        return unless item

        if item.is_a?(Hash)
          device = __fetch(item, :device) || __fetch(item, :id) || __fetch(item, :number) || device
          return unless device

          calibration_present, calibration = __fetch_pair(item, :calibration, :value)
          calibration_present &&= !calibration.nil?
          next_device = __fetch(item, :next_device) || __fetch(item, :next) || __fetch(item, :redirect)
          entries[device] = Entry.new(calibration_present, calibration, next_device)
        elsif item.respond_to?(:calibration) &&
              (item.respond_to?(:next_device) || item.respond_to?(:next))
          calibration = item.calibration
          next_device = item.respond_to?(:next_device) ? item.next_device : item.next
          entries[device] = Entry.new(!calibration.nil?, calibration, next_device)
        elsif item.is_a?(Array)
          next_device, calibration = item
          entries[device] = Entry.new(!calibration.nil?, calibration, next_device)
        else
          entries[device] = Entry.new(true, item, nil)
        end
      end

      def __fetch(hash, key)
        return hash[key] if hash.key?(key)

        string_key = key.to_s
        return hash[string_key] if hash.key?(string_key)

        nil
      end

      def __fetch_pair(hash, *keys)
        keys.each do |key|
          return [true, __fetch(hash, key)] if hash.key?(key) || hash.key?(key.to_s)
        end

        [false, nil]
      end

      def __device_value(value)
        value.respond_to?(:device) ? value.device : value
      end

      def __already_visited?(request_state, device)
        request_state[:visited].any? { |visited| visited == device }
      end

      def __result(request, request_state, status, value = nil)
        Result.new(
          status,
          value,
          request_state[:path].dup,
          request.site,
          request.version,
          request_state[:steps].dup
        )
      end

      def pending
        @executor.trace_requests_by_reader[@reader_key]
      end

      def loaded
        @executor.trace_results_by_reader[@reader_key]
      end
    end

    class ReaderGroup
      attr_reader :site, :version, :items

      def initialize(site, version)
        @site = site
        @version = version
        @items = []
      end
    end

    class ReaderBatch
      attr_reader :site, :version, :devices

      def initialize(site, version, devices)
        @site = site
        @version = version
        @devices = devices.freeze
      end

      alias_method :items, :devices

      def each(&block)
        devices.each(&block)
      end

      def to_a
        devices.dup
      end

      def inspect
        "#<BatchLoader::Trace::ReaderBatch site=#{site.inspect} version=#{version.inspect} devices=#{devices.inspect}>"
      end
    end

    class Entry
      attr_reader :calibration, :next_device

      def initialize(calibration_present, calibration, next_device)
        @calibration_present = calibration_present
        @calibration = calibration
        @next_device = next_device
      end

      def calibration?
        @calibration_present
      end
    end
  end
end
