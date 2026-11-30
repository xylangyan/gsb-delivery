require 'fileutils'
require "uri"

require 'prometheus/client/data_stores/handover'

module Prometheus
  module Client
    module DataStores
      # Stores data in binary files, one file per process and per metric.
      # This is generally the recommended store to use to deal with pre-fork servers and
      # other "multi-process" scenarios.
      #
      # Each process will get a file for a metric, and it will manage its contents by
      # storing keys next to binary-encoded Floats, and keeping track of the offsets of
      # those Floats, to be able to update them directly as they increase.
      #
      # When exporting metrics, the process that gets scraped by Prometheus  will find
      # all the files that apply to a metric, read their contents, and aggregate them
      # (generally that means SUMming the values for each labelset).
      #
      # In order to do this, each Metric needs an `:aggregation` setting, specifying how
      # to aggregate the multiple possible values we can get for each labelset. By default,
      # Counters, Histograms and Summaries get `SUM`med, and Gauges will report `ALL`
      # values, tagging each one with a `pid` label.
      # For Gauges, it's also possible to set `SUM`, MAX` or `MIN` as aggregation, to get
      # the highest / lowest value / or the sum of all the processes / threads.
      #
      # Before using this Store, please read the "`DirectFileStore` caveats and things to
      # keep in mind" section of the main README in this repository. It includes a number
      # of important things to keep in mind.

      class DirectFileStore
        class InvalidStoreSettingsError < StandardError; end
        AGGREGATION_MODES = [MAX = :max, MIN = :min, SUM = :sum, ALL = :all, MOST_RECENT = :most_recent]
        DEFAULT_METRIC_SETTINGS = { aggregation: SUM }
        DEFAULT_GAUGE_SETTINGS = { aggregation: ALL }

        # DirectFileStore also accepts an optional, explicitly-enabled
        # `handover:`. When a Handover is given, a metric can opt in with
        # `handover: true` in its store settings. Every handover-tracked
        # observation is then stamped with its source and a monotonic sequence
        # number, and exports dedupe overlapping files across a worker hand-off
        # so each observation is counted exactly once. Several collection sources
        # can feed the same metric; each source is handed over independently.
        # Metrics that don't opt in keep the historical behavior unchanged.
        def initialize(dir:, handover: nil)
          @store_settings = { dir: dir }
          @handover = handover
          FileUtils.mkdir_p(dir)
        end

        def for_metric(metric_name, metric_type:, metric_settings: {})
          default_settings = DEFAULT_METRIC_SETTINGS
          if metric_type == :gauge
            default_settings = DEFAULT_GAUGE_SETTINGS
          end

          settings = default_settings.merge(metric_settings)
          validate_metric_settings(metric_type, settings)

          MetricStore.new(metric_name: metric_name,
                          store_settings: @store_settings,
                          metric_settings: settings,
                          handover: @handover)
        end

        private

        def validate_metric_settings(metric_type, metric_settings)
          unless metric_settings.has_key?(:aggregation) &&
            AGGREGATION_MODES.include?(metric_settings[:aggregation])
            raise InvalidStoreSettingsError,
                  "Metrics need a valid :aggregation key"
          end

          unless (metric_settings.keys - [:aggregation, :handover]).empty?
            raise InvalidStoreSettingsError,
                  "Only :aggregation and :handover settings can be specified"
          end

          if metric_settings[:aggregation] == MOST_RECENT && metric_type != :gauge
            raise InvalidStoreSettingsError,
                  "Only :gauge metrics support :most_recent aggregation"
          end

          if metric_settings[:handover] && @handover.nil?
            raise InvalidStoreSettingsError,
                  "handover: true requires the DirectFileStore to be configured " \
                  "with a Handover"
          end
        end

        class MetricStore
          attr_reader :metric_name, :store_settings

          # Internal labels carrying the collection source and its monotonic
          # observation sequence number for a handover-tracked observation. They
          # are internal to the store and stripped again before values are
          # returned.
          SOURCE_LABEL = :__source__
          OBSERVATION_LABEL = :__observation__

          def initialize(metric_name:, store_settings:, metric_settings:, handover: nil)
            @metric_name = metric_name
            @store_settings = store_settings
            @values_aggregation_mode = metric_settings[:aggregation]
            @handover = handover
            @handover_enabled = metric_settings[:handover] == true
            @store_opened_by_pid = nil

            @lock = Monitor.new
          end

          # Whether this metric participates in an explicit worker handover.
          # Metrics that return false keep the historical behavior unchanged.
          def handover_enabled?
            !@handover.nil? && @handover_enabled
          end

          # Reserves and returns the next monotonic observation sequence number
          # for `source`. The number is unique across the whole handover lineage
          # of that source: it is anchored to the source's last confirmed
          # observation recorded on the handover note, so an incoming worker
          # never reuses a number the outgoing worker already wrote.
          def begin_observation(source)
            require_handover!
            source = source.to_s
            note = registered_note(source)

            in_process_sync do
              cursors = (@observation_cursors ||= {})
              # Anchor above both the confirmed boundary and any sequence already
              # on disk. The latter matters after a restart: observations above
              # the boundary may still be pending, so a fresh number must not
              # collide with them.
              cursors[source] ||= [note["last_observation"], high_water_mark(source)].max
              cursors[source] += 1
            end
          end

          # Runs the passed block as one observation of `source`, stamping every
          # counter increment inside it with the source and a monotonic sequence
          # number so all internal counters of a histogram/summary share one
          # identity.
          #
          # With no `sequence`, a fresh number is reserved above the source's last
          # confirmed observation. Pass an explicit `sequence` to re-persist an
          # observation handed over from the outgoing worker: it keeps its
          # original identity, so the export dedupes both on-disk copies instead
          # of counting it twice.
          #
          # Only the in-process monitor is taken here: the metric's own
          # `synchronize` (e.g. inside Histogram#observe) already provides the
          # cross-process file lock around each multi-counter update. Taking the
          # file lock again would, on unlock, release the outer lock because
          # flock is not reference counted.
          def observation(source, sequence = nil)
            require_handover!
            source = source.to_s
            registered_note(source)
            sequence = Integer(sequence || begin_observation(source))

            in_process_sync do
              previous_source = @current_source
              previous_observation = @current_observation
              @current_source = source
              @current_observation = sequence
              begin
                yield sequence
              ensure
                @current_source = previous_source
                @current_observation = previous_observation
              end
            end
          end

          # Marks observation `sequence` of `source` as confirmed by both sides
          # and records it on the handover note as the source's new last
          # confirmed observation for the current handover generation.
          def confirm_observation(source, sequence)
            require_handover!
            source = source.to_s
            note = registered_note(source)
            @handover.confirm(source,
                              last_observation: sequence,
                              buckets: note["buckets"])
          end

          # Synchronize is used to do a multi-process Mutex, when incrementing multiple
          # values at once, so that the other process, reading the file for export, doesn't
          # get incomplete increments.
          #
          # `in_process_sync`, instead, is just used so that two threads don't increment
          # the same value and get a context switch between read and write leading to an
          # inconsistency
          def synchronize
            in_process_sync do
              internal_store.with_file_lock do
                yield
              end
            end
          end

          def set(labels:, val:)
            in_process_sync do
              internal_store.write_value(store_key(labels), val.to_f)
            end
          end

          def increment(labels:, by: 1)
            if @values_aggregation_mode == DirectFileStore::MOST_RECENT
              raise InvalidStoreSettingsError,
                    "The :most_recent aggregation does not support the use of increment"\
                      "/decrement"
            end

            key = store_key(labels)
            in_process_sync do
              internal_store.increment_value(key, by.to_f)
            end
          end

          def get(labels:)
            in_process_sync do
              internal_store.read_value(store_key(labels))
            end
          end

          def all_values(wait_for_pending: false, timeout: 5.0)
            return legacy_all_values unless handover_enabled?

            if wait_for_pending
              wait_for_handover(timeout: timeout)
            end

            handover_all_values
          end

          # Verification provenance for the current attested view of a handover
          # metric, keyed by collection source. For each source it states which
          # handover generation was verified, which old bucket layout (if any) is
          # still reusable for the confirmed segment, and which observation
          # sequences are still pending real confirmation.
          def handover_report
            require_handover!

            notes = @handover.snapshot
            sequences_by_source = observation_sequences

            # Only report on sources that actually feed this metric's files.
            sequences_by_source.each_with_object({}) do |(source, sequences), report|
              note = notes[source]
              next unless note

              previous = @handover.previous_note_for(source)
              boundary = note["last_observation"]

              report[source.to_sym] = {
                source: source.to_sym,
                generation: note["generation"],
                last_observation: boundary,
                buckets: note["buckets"],
                reusable_buckets: reusable_bucket_layout(note, previous),
                confirmed_observations: sequences.select { |seq| seq <= boundary }.sort,
                pending_observations: sequences.select { |seq| seq > boundary }.sort,
              }
            end
          end

          private

          def legacy_all_values
            stores_data = Hash.new{ |hash, key| hash[key] = [] }

            # There's no need to call `synchronize` here. We're opening a second handle to
            # the file, and `flock`ing it, which prevents inconsistent reads
            stores_for_metric.each do |file_path|
              begin
                store = FileMappedDict.new(file_path, true)
                store.all_values.each do |(labelset_qs, v, ts)|
                  # Labels come as a query string
                  # "foo=bar&x=y" => { foo: "bar", x: "y" }
                  label_set = URI.decode_www_form(labelset_qs).to_h.transform_keys(&:to_sym)

                  stores_data[label_set] << [v, ts]
                end
              ensure
                store.close if store
              end
            end

            # Aggregate all the different values for each label_set
            aggregate_hash = Hash.new { |hash, key| hash[key] = 0.0 }
            stores_data.each_with_object(aggregate_hash) do |(label_set, values), acc|
              acc[label_set] = aggregate_values(values)
            end
          end

          def handover_all_values
            # One consistent pass over every process file. The handover notes are
            # read separately (by #handover_report / #wait_for_handover) as the
            # attested view; here the on-disk row identity guarantees both
            # cross-process dedup and that no sibling counter is dropped.
            counted_rows = {}
            stores_data = Hash.new { |hash, key| hash[key] = [] }

            # There's no need to call `synchronize` here. We're opening a second
            # handle to the file, and `flock`ing it, which prevents inconsistent
            # reads. Files are read in pid order so, for an observation present in
            # both workers during the overlap, the outgoing side's copy is the one
            # retained and the duplicate is dropped.
            stores_for_metric.sort.each do |file_path|
              begin
                store = FileMappedDict.new(file_path, true)
                store.all_values.each do |(labelset_qs, v, ts)|
                  labels = URI.decode_www_form(labelset_qs).to_h.transform_keys(&:to_sym)
                  tracked = labels.key?(SOURCE_LABEL) && labels.key?(OBSERVATION_LABEL)

                  if tracked
                    # The same observation re-persisted in another worker produces
                    # a byte-identical key (same source, sequence and counter, e.g.
                    # one bucket or the sum). Dedupe on that full row identity so a
                    # duplicated observation is counted once, while its different
                    # sibling counters are all retained.
                    next if counted_rows.key?(labelset_qs)

                    counted_rows[labelset_qs] = true
                  end

                  labels.delete(SOURCE_LABEL)
                  labels.delete(OBSERVATION_LABEL)
                  stores_data[labels] << [v, ts]
                end
              ensure
                store.close if store
              end
            end

            aggregate_hash = Hash.new { |hash, key| hash[key] = 0.0 }
            stores_data.each_with_object(aggregate_hash) do |(label_set, values), acc|
              acc[label_set] = aggregate_values(values)
            end
          end

          # Blocks until every observation on disk for every source of this
          # metric has been confirmed on its handover note, i.e. the in-progress
          # hand-overs have no pending ("待签") results left. Raises if the
          # timeout elapses first.
          def wait_for_handover(timeout:)
            deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + timeout
            loop do
              pending = handover_report.any? do |_source, info|
                !info[:pending_observations].empty?
              end
              break unless pending

              remaining = deadline - Process.clock_gettime(Process::CLOCK_MONOTONIC)
              if remaining <= 0
                raise Handover::HandoverError,
                      "timed out waiting for hand-over of metric #{@metric_name}"
              end

              sleep(0.01)
            end
          end

          # Returns observation sequences present on disk, grouped by source.
          def observation_sequences
            sequences = Hash.new { |hash, source| hash[source] = [] }
            stores_for_metric.sort.each do |file_path|
              begin
                store = FileMappedDict.new(file_path, true)
                store.all_values.each do |(labelset_qs, _v, _ts)|
                  labels = URI.decode_www_form(labelset_qs).to_h.transform_keys(&:to_sym)
                  source = labels[SOURCE_LABEL]
                  sequence = labels[OBSERVATION_LABEL]
                  sequences[source] << Integer(sequence) if source && sequence
                end
              ensure
                store.close if store
              end
            end
            sequences.each_value(&:uniq!)
          end

          # Highest observation sequence for a source already on disk in any
          # process file, or 0 if there is none.
          def high_water_mark(source)
            observation_sequences.fetch(source.to_s, []).max || 0
          end

          def require_handover!
            unless handover_enabled?
              raise InvalidStoreSettingsError,
                    "handover operations are only available for a metric with " \
                    "store_settings handover: true on a Handover-enabled store"
            end
          end

          def registered_note(source)
            @handover.note_for(source) ||
              raise(InvalidStoreSettingsError,
                    "Unknown handover source: #{source}. Register it with Handover#register first")
          end

          # After a rotation the confirmed segment was recorded under an older
          # bucket layout. That layout is reusable as-is for the confirmed
          # observations; the new layout only applies to fresh observations, so
          # historical unknown segments are never re-bucketed against it.
          def reusable_bucket_layout(note, previous_note)
            if previous_note && previous_note["generation"] < note["generation"]
              previous_note["buckets"]
            else
              note["buckets"]
            end
          end

          def in_process_sync
            @lock.synchronize { yield }
          end

          def store_key(labels)
            labels = labels.dup

            if handover_enabled? && @current_observation
              labels[SOURCE_LABEL] = @current_source
              labels[OBSERVATION_LABEL] = Integer(@current_observation)
            end

            if @values_aggregation_mode == ALL
              labels[:pid] = process_id
            end

            URI.encode_www_form(labels.to_a.sort)
          end

          def internal_store
            if @store_opened_by_pid != process_id
              @store_opened_by_pid = process_id
              @internal_store = FileMappedDict.new(filemap_filename)
            else
              @internal_store
            end
          end

          # Filename for this metric's PStore (one per process)
          def filemap_filename
            filename = "metric_#{ metric_name }___#{ process_id }.bin"
            File.join(@store_settings[:dir], filename)
          end

          def stores_for_metric
            Dir.glob(File.join(@store_settings[:dir], "metric_#{ metric_name }___*"))
          end

          def process_id
            Process.pid
          end

          def aggregate_values(values)
            # Each entry in the `values` array is a tuple of `value` and `timestamp`,
            # so for all aggregations except `MOST_RECENT`, we need to only take the
            # first value in each entry and ignore the second.
            if @values_aggregation_mode == MOST_RECENT
              latest_tuple = values.max { |a,b| a[1] <=> b[1] }
              latest_tuple.first # return the value without the timestamp
            else
              values = values.map(&:first) # Discard timestamps

              if @values_aggregation_mode == SUM
                values.inject { |sum, element| sum + element }
              elsif @values_aggregation_mode == MAX
                values.max
              elsif @values_aggregation_mode == MIN
                values.min
              elsif @values_aggregation_mode == ALL
                values.first
              else
                raise InvalidStoreSettingsError,
                      "Invalid Aggregation Mode: #{ @values_aggregation_mode }"
              end
            end
          end
        end

        private_constant :MetricStore

        # A dict of doubles, backed by an file we access directly as a byte array.
        #
        # The file starts with a 4 byte int, indicating how much of it is used.
        # Then 4 bytes of padding.
        # There's then a number of entries, consisting of a 4 byte int which is the
        # size of the next field, a utf-8 encoded string key, padding to an 8 byte
        # alignment, and then a 8 byte float which is the value, and then a 8 byte
        # float which is the unix timestamp when the value was set.
        class FileMappedDict
          INITIAL_FILE_SIZE = 1024*1024

          attr_reader :capacity, :used, :positions

          def initialize(filename, readonly = false)
            @positions = {}
            @used = 0

            open_file(filename, readonly)
            @used = @f.read(4).unpack('l')[0] if @capacity > 0

            if @used > 0
              # File already has data. Read the existing values
              with_file_lock { populate_positions }
            else
              # File is empty. Init the `used` counter, if we're in write mode
              if !readonly
                @used = 8
                @f.seek(0)
                @f.write([@used].pack('l'))
              end
            end
          end

          # Return a list of key-value pairs
          def all_values
            with_file_lock do
              @positions.map do |key, pos|
                @f.seek(pos)
                value, timestamp = @f.read(16).unpack('dd')
                [key, value, timestamp]
              end
            end
          end

          def read_value(key)
            if !@positions.has_key?(key)
              init_value(key)
            end

            pos = @positions[key]
            @f.seek(pos)
            @f.read(8).unpack('d')[0]
          end

          def write_value(key, value)
            if !@positions.has_key?(key)
              init_value(key)
            end

            now = Process.clock_gettime(Process::CLOCK_MONOTONIC)
            pos = @positions[key]
            @f.seek(pos)
            @f.write([value, now].pack('dd'))
            @f.flush
          end

          def increment_value(key, by)
            if !@positions.has_key?(key)
              init_value(key)
            end

            pos = @positions[key]
            @f.seek(pos)
            value = @f.read(8).unpack('d')[0]

            now = Process.clock_gettime(Process::CLOCK_MONOTONIC)
            @f.seek(-8, :CUR)
            @f.write([value + by, now].pack('dd'))
            @f.flush
          end

          def close
            @f.close
          end

          def with_file_lock
            @f.flock(File::LOCK_EX)
            yield
          ensure
            @f.flock(File::LOCK_UN)
          end

          private

          def open_file(filename, readonly)
            mode = if readonly
                     "r"
                   elsif File.exist?(filename)
                     "r+b"
                   else
                     "w+b"
                   end

            @f = File.open(filename, mode)
            if @f.size == 0 && !readonly
              resize_file(INITIAL_FILE_SIZE)
            end
            @capacity = @f.size
          end

          def resize_file(new_capacity)
            @f.truncate(new_capacity)
          end

          # Initialize a value. Lock must be held by caller.
          def init_value(key)
            # Pad to be 8-byte aligned.
            padded = key + (' ' * (8 - (key.length + 4) % 8))
            value = [padded.length, padded, 0.0, 0.0].pack("lA#{padded.length}dd")
            while @used + value.length > @capacity
              @capacity *= 2
              resize_file(@capacity)
            end
            @f.seek(@used)
            @f.write(value)
            @used += value.length
            @f.seek(0)
            @f.write([@used].pack('l'))
            @f.flush
            @positions[key] = @used - 16
          end

          # Read position of all keys. No locking is performed.
          def populate_positions
            @f.seek(8)
            while @f.pos < @used
              padded_len = @f.read(4).unpack('l')[0]
              key = @f.read(padded_len).unpack("A#{padded_len}")[0].strip
              @positions[key] = @f.pos
              @f.seek(16, :CUR)
            end
          end
        end
      end
    end
  end
end
