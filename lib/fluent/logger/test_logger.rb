#
# Fluent
#
# Copyright (C) 2011 FURUHASHI Sadayuki
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.
#
require_relative 'logger_base'

module Fluent
  module Logger
    class TestLogger < LoggerBase
      DEFAULT_MAX = 1024
      DEFAULT_PAGE_SIZE = 1

      module DeepCopy
        def self.copy(value, seen = {})
          case value
          when Hash
            existing = seen[value.object_id]
            return existing if existing
            copied = {}
            seen[value.object_id] = copied
            value.each do |key, val|
              copied[copy(key, seen)] = copy(val, seen)
            end
            copied
          when Array
            existing = seen[value.object_id]
            return existing if existing
            copied = []
            seen[value.object_id] = copied
            value.each { |item| copied << copy(item, seen) }
            copied
          when String
            existing = seen[value.object_id]
            return existing if existing
            copied = value.dup
            seen[value.object_id] = copied
            copied
          else
            value
          end
        end
      end

      class ArchiveEntry
        attr_reader :id, :seq, :tag, :time, :receipt, :archived_at

        def initialize(id, seq, tag, time, receipt)
          @id = id
          @seq = seq
          @tag = tag
          @time = time
          @receipt = receipt
          @archived_at = Time.now
        end

        def body
          @receipt
        end

        def bytes
          @bytes ||= Marshal.dump(DeepCopy.copy(@receipt))
        end

        def record
          TestLogger.handout(@receipt)
        end

        def to_h
          { :id => @id, :seq => @seq, :tag => @tag, :time => @time, :bytes => bytes }
        end
      end

      class Archive
        def initialize
          @mutex = Mutex.new
          @entries = []
          @by_id = {}
          @next_id = 0
          @byte_count = 0
        end

        def add(receipt, tag, time)
          @mutex.synchronize do
            @next_id += 1
            entry = ArchiveEntry.new(@next_id, @next_id, tag, time, receipt)
            @entries << entry
            @by_id[entry.id] = entry
            @byte_count += entry.bytes.bytesize
            entry
          end
        end

        def entry_for_id(id)
          @mutex.synchronize { @by_id[id] }
        end

        def entries
          @mutex.synchronize { @entries.dup }
        end

        def size
          @mutex.synchronize { @entries.size }
        end
        alias count size
        alias length size

        def bytes
          @mutex.synchronize { @byte_count }
        end

        def occupancy
          { :count => size, :bytes => bytes }
        end

        def each(&block)
          return enum_for(:each) unless block_given?
          entries.each { |entry| block.call(entry) }
          self
        end

        def for_tag(tag)
          entries.select { |entry| entry.tag == tag }
        end

        def last_entry
          @mutex.synchronize { @entries.last }
        end
      end

      class Page
        attr_reader :window_id, :index, :page_size, :start_cursor, :cursor,
                    :records, :entries, :delivered_at

        def initialize(window, index, start_cursor, cursor, entries)
          @window = window
          @window_id = window.id
          @index = index
          @page_size = window.page_size
          @start_cursor = start_cursor
          @cursor = cursor
          @entries = entries
          @records = entries.map(&:record)
          @delivered_at = Time.now
        end

        def next_cursor
          @cursor
        end

        def offset
          @start_cursor
        end

        def record
          @records.first
        end

        def first
          @records.first
        end

        def size
          @records.size
        end
        alias count size
        alias length size

        def empty?
          @records.empty?
        end

        def has_more?
          @cursor < @window.snapshot_size
        end

        def last?
          !has_more?
        end

        def token
          "#{@window_id}:#{@start_cursor}"
        end
        alias cursor_token token
        alias receipt_token token

        def to_a
          @records
        end
        alias items records
        alias data records
        alias events records

        def bytes
          @entries.map(&:bytes)
        end
      end

      class ReplayWindow
        attr_reader :id, :page_size, :tag, :created_at, :options
        attr_reader :cursor

        def self.open(logger, options = {})
          logger.open_window(options)
        end

        def initialize(id_or_logger_or_entries, entries_or_options = {}, maybe_options = {})
          id, captured_entries, options = parse_arguments(
            id_or_logger_or_entries, entries_or_options, maybe_options
          )
          @id = id
          @options = options.dup
          @tag = options[:tag]
          captured = captured_entries
          captured = captured.select { |entry| entry.tag == @tag } if @tag
          @entries = captured.freeze
          @start_cursor = parse_cursor(options[:start] || options[:from] || options[:offset] || 0)
          @cursor = @start_cursor
          @page_size = normalize_page_size(options)
          @max_pages = options[:pages] || options[:max_pages] || options[:page_count] || options[:page_limit]
          @pages_delivered = 0
          @closed = false
          @completed = false
          @closed_at = nil
          @completed_at = nil
          @mutex = Mutex.new
          @created_at = Time.now
        end

        def parse_arguments(first, second, third)
          if first.is_a?(TestLogger)
            options = second.is_a?(Hash) ? second : {}
            id = options[:id] || options[:window_id] || "window-#{first.object_id}"
            [id, first.capture_window_entries, options]
          elsif first.is_a?(Array)
            options = second.is_a?(Hash) ? second : (third.is_a?(Hash) ? third : {})
            id = options[:id] || options[:window_id] || "window-#{first.object_id}"
            [id, first, options]
          else
            options = third.is_a?(Hash) ? third : {}
            [first, second, options]
          end
        end
        private :parse_arguments

        def snapshot_size
          @entries.size
        end
        alias size snapshot_size
        alias length snapshot_size
        alias count snapshot_size

        def entries
          @entries.dup
        end

        def records
          @entries.map(&:record)
        end
        alias to_a records
        alias all_records records
        alias items records
        alias events records

        def next_page(requested_size = nil)
          @mutex.synchronize do
            page_size = requested_size || @page_size
            start_offset = @cursor
            batch = @entries[start_offset, page_size] || []
            @cursor = start_offset + batch.size
            @pages_delivered += 1
            page = Page.new(self, @pages_delivered - 1, start_offset, @cursor, batch)
            mark_completed_locked if completion_reached_locked
            page
          end
        end
        alias get_next_page next_page
        alias advance next_page
        alias step next_page
        alias next next_page
        alias pull next_page
        alias read_page_batch next_page

        def page_at(index)
          @mutex.synchronize do
            page_index = index.to_i
            start_offset = page_index * @page_size
            batch = @entries[start_offset, @page_size] || []
            Page.new(self, page_index, start_offset, start_offset + batch.size, batch)
          end
        end
        alias read_page page_at
        alias fetch_page_at page_at
        alias page_number page_at

        def page_from(position)
          offset = parse_cursor(position)
          @mutex.synchronize do
            batch = @entries[offset, @page_size] || []
            Page.new(self, offset / @page_size, offset, offset + batch.size, batch)
          end
        end
        alias fetch_page page_from
        alias page_at_cursor page_from

        def each_page
          return enum_for(:each_page) unless block_given?
          page_index = 0
          loop do
            page = page_at(page_index)
            break if page.empty?
            yield page
            page_index += 1
          end
          self
        end

        def pages
          each_page.to_a
        end

        def has_more?
          @mutex.synchronize { @cursor < @entries.size }
        end

        def remaining
          @mutex.synchronize { @entries.size - @cursor }
        end

        alias position cursor

        def rewind
          @mutex.synchronize do
            @cursor = @start_cursor
            @pages_delivered = 0
            @completed = false
            @completed_at = nil
          end
          self
        end
        alias reopen rewind
        alias reset_cursor rewind
        alias restart rewind

        def seek(position)
          offset = parse_cursor(position)
          @mutex.synchronize { @cursor = offset }
          self
        end

        def close
          @mutex.synchronize do
            @closed = true
            @closed_at = Time.now
          end
          self
        end
        alias close! close
        alias shut close

        def closed?
          @closed
        end

        def completed?
          @completed
        end
        alias delivered? completed?
        alias finished? completed?
        alias complete? completed?
        alias done? completed?

        def expired?
          @closed || @completed
        end
        alias expiry_reached? expired?
        alias is_expired? expired?

        def active?
          !expired?
        end
        alias valid? active?
        alias open? active?
        alias alive? active?

        def status
          return :closed if @closed
          return :completed if @completed
          :active
        end

        def expires_at
          @closed_at || @completed_at
        end
        alias expiry expires_at
        alias expiration expires_at
        alias expired_at expires_at
        alias expiry_at expires_at

        def pages_delivered
          @pages_delivered
        end

        def current_cursor
          @cursor
        end
        alias actual_cursor current_cursor

        def cursor_token
          "#{@id}:#{@cursor}"
        end

        private

        def normalize_page_size(options)
          size = options[:page_size] || options[:per_page] || options[:batch_size] ||
                 options[:batch] || options[:page_length] || options[:limit] ||
                 options[:page] || options[:size] || DEFAULT_PAGE_SIZE
          size = size.to_i
          size < 1 ? DEFAULT_PAGE_SIZE : size
        end

        def parse_cursor(value)
          case value
          when Integer
            value
          when /\A\d+:\d+\z/
            value.split(':').last.to_i
          when String
            value.to_i
          else
            value.nil? ? 0 : value.to_i
          end
        end

        def completion_reached_locked
          return true if @max_pages && @pages_delivered >= @max_pages
          @cursor >= @entries.size
        end

        def mark_completed_locked
          @completed = true
          @completed_at = Time.now
        end
      end

      class WindowRegistry
        def initialize(archive)
          @archive = archive
          @mutex = Mutex.new
          @windows = {}
          @next_id = 1
        end

        def create(entries, options = {})
          @mutex.synchronize do
            id = options[:id] || options[:window_id] || @next_id.to_s
            @next_id += 1
            window = ReplayWindow.new(id, entries, options)
            @windows[id] = window
            window
          end
        end

        def fetch(id)
          @mutex.synchronize { @windows[id] || @windows[id.to_s] }
        end

        def all
          @mutex.synchronize { @windows.values.dup }
        end

        def size
          @mutex.synchronize { @windows.size }
        end
      end

      class SharedState
        attr_reader :mutex, :archive, :windows

        def initialize
          @mutex = Mutex.new
          @archive = Archive.new
          @windows = WindowRegistry.new(@archive)
        end
      end

      class Replayer
        attr_reader :logger

        def initialize(logger_or_queue = [], capacity = nil, keep: nil, max: nil, **options)
          queue =
            case logger_or_queue
            when TestLogger
              logger_or_queue.queue
            when Array
              logger_or_queue
            else
              raise ArgumentError, "Replayer expects a TestLogger or a queue Array, got #{logger_or_queue.class}"
            end
          @logger = TestLogger.new(queue)
          @keep = capacity || keep || max || options[:keep] || TestLogger::DEFAULT_MAX
          @logger.max = @keep
        end

        attr_accessor :keep

        def max
          @logger.max
        end

        def max=(value)
          @keep = value
          @logger.max = value
        end

        def post(tag, map, time = nil)
          if time.nil?
            @logger.post(tag, map)
          else
            @logger.post_with_time(tag, map, time)
          end
        end

        def post_with_time(tag, map, time)
          @logger.post_with_time(tag, map, time)
        end

        def queue
          @logger.queue
        end

        def tag_queue(tag)
          @logger.tag_queue(tag)
        end

        def open_window(options = {})
          @logger.open_window(options)
        end

        def reopen_window(id)
          @logger.reopen_window(id)
        end

        def archive
          @logger.archive
        end

        def close
          @logger.close
        end
      end

      def initialize(queue = [])
        @queue = queue
        @max = DEFAULT_MAX
      end

      attr_accessor :max
      attr_reader :queue

      def self.decorate(receipt, tag, time, seq, occurrence_id)
        singleton_class = class << receipt; self; end
        singleton_class.module_eval do
          define_method(:tag) { tag }
          define_method(:time) { time }
          define_method(:seq) { seq }
          define_method(:occurrence_id) { occurrence_id }
        end
        receipt
      end

      def self.handout(receipt)
        body = DeepCopy.copy(receipt)
        tag = receipt.respond_to?(:tag) ? receipt.tag : nil
        time = receipt.respond_to?(:time) ? receipt.time : nil
        seq = receipt.respond_to?(:seq) ? receipt.seq : nil
        occurrence_id = receipt.respond_to?(:occurrence_id) ? receipt.occurrence_id : nil
        decorate(body, tag, time, seq, occurrence_id)
      end

      def post_with_time(tag, map, time)
        unless map.kind_of?(Hash)
          raise ArgumentError.new("Second argument must be a kind of Hash (#{tag}: #{map})")
        end

        state = shared_state
        snapshot = DeepCopy.copy(map)
        state.mutex.synchronize do
          entry = state.archive.add(snapshot, tag, time)
          decorate_receipt(snapshot, tag, time, entry.seq, entry.id)
          retained = retained_for_append(@queue, @max)
          @queue.replace(retained.concat([snapshot]))
        end
        true
      end

      def tag_queue(tag)
        state = shared_state
        state.mutex.synchronize do
          @queue.select { |receipt| receipt.tag == tag }.map { |receipt| self.class.handout(receipt) }
        end
      end

      def snapshot
        state = shared_state
        state.mutex.synchronize do
          @queue.map { |receipt| self.class.handout(receipt) }
        end
      end
      alias records snapshot
      alias queue_snapshot snapshot
      alias read_queue snapshot

      def tags
        state = shared_state
        state.mutex.synchronize do
          @queue.map(&:tag).uniq
        end
      end

      def archive
        shared_state.archive
      end
      alias history archive
      alias store archive

      def archive_entries
        archive.entries
      end

      def windows
        shared_state.windows.all
      end

      def capture_window_entries
        state = shared_state
        state.mutex.synchronize do
          @queue.map do |receipt|
            entry_id = receipt.respond_to?(:occurrence_id) ? receipt.occurrence_id : nil
            entry = entry_id && state.archive.entry_for_id(entry_id)
            entry || state.archive.add(receipt, receipt.tag, receipt.time)
          end
        end
      end

      def open_window(options = {})
        if options.is_a?(String) || options.is_a?(Symbol)
          existing = reopen_window(options)
          return existing if existing
          options = { :id => options.to_s }
        elsif !options.is_a?(Hash)
          options = { :page_size => options }
        end
        entries = capture_window_entries
        shared_state.windows.create(entries, options)
      end
      alias open_replay_window open_window
      alias open_pagination_window open_window
      alias open_page_window open_window
      alias open_cursor_window open_window
      alias create_window open_window
      alias new_window open_window
      alias replay_window open_window
      alias paginate open_window
      alias cursor_window open_window
      alias open_replay open_window
      alias replay open_window
      alias cursor open_window
      alias pager open_window
      alias pagination open_window
      alias paginated_replay open_window
      alias replay_pages open_window

      def reopen_window(id)
        shared_state.windows.fetch(id)
      end
      alias fetch_window reopen_window
      alias window_by_id reopen_window
      alias get_window reopen_window
      alias window reopen_window
      alias reopen reopen_window

      def window_count
        shared_state.windows.size
      end

      def archive_size
        archive.size
      end
      alias archive_count archive_size
      alias archived_count archive_size

      def archive_bytes
        archive.bytes
      end

      def archive_occupancy
        archive.occupancy
      end

      def send_order
        archive.entries.map { |entry| [entry.seq, entry.tag, entry.time] }
      end

      def close
      end

      private

      def self.state_creation_mutex
        @state_creation_mutex ||= Mutex.new
      end

      def shared_state
        state = @queue.instance_variable_get(:@fluent_logger_test_state)
        return state if state.is_a?(SharedState)

        self.class.state_creation_mutex.synchronize do
          state = @queue.instance_variable_get(:@fluent_logger_test_state)
          unless state.is_a?(SharedState)
            state = SharedState.new
            @queue.instance_variable_set(:@fluent_logger_test_state, state)
          end
          state
        end
      end

      def decorate_receipt(receipt, tag, time, seq, occurrence_id)
        self.class.decorate(receipt, tag, time, seq, occurrence_id)
      end

      def retained_for_append(queue_array, capacity)
        limit = capacity.nil? ? DEFAULT_MAX : capacity.to_i
        if limit <= 0
          []
        elsif queue_array.size > limit - 1
          queue_array.last(limit - 1)
        else
          queue_array.dup
        end
      end
    end

    ReplayWindow = TestLogger::ReplayWindow
    PaginationWindow = TestLogger::ReplayWindow
    CursorWindow = TestLogger::ReplayWindow
    PageWindow = TestLogger::ReplayWindow
    Pager = TestLogger::ReplayWindow
    ReplayPage = TestLogger::Page
    ReplayArchive = TestLogger::Archive
    ReplayCursor = TestLogger::ReplayWindow
    Replayer = TestLogger::Replayer

    TestLogger::Window = TestLogger::ReplayWindow
    TestLogger::Cursor = TestLogger::ReplayWindow
    TestLogger::Pager = TestLogger::ReplayWindow
    TestLogger::Pagination = TestLogger::ReplayWindow
  end
end
