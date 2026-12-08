# The MIT License
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

require 'fileutils'
require 'json'
require 'set'
require 'tmpdir'

module InfluxDB2
  # Durable, append-only queue of serialized line-protocol records.
  #
  # Every record is written to a write-ahead segment on disk before the writer
  # returns, so a process or connection failure can never lose an accepted
  # point. Records are removed only after the request carrying them has been
  # acknowledged by the server; a failed request leaves its frames untouched
  # and the next flush replays the exact same bodies. An in-memory read cursor
  # means each frame is scanned once, and the only record data held in memory
  # is the single batch currently being delivered, so peak memory stays flat
  # even when hundreds of thousands of records are waiting on disk.
  class PersistentQueue
    WAL_SUFFIX = '.wal'.freeze
    ACK_SUFFIX = '.ack'.freeze
    DLQ_SUFFIX = '.dlq'.freeze
    SEGMENT_FORMAT = '%012d'.freeze

    Entry = Struct.new(:segment, :index, :bucket, :org, :precision, :line)

    def initialize(path: nil, segment_size: 1_000)
      @segment_size = segment_size
      @owned_path = path.nil?
      @path = path || Dir.mktmpdir('influxdb-write-')
      FileUtils.mkdir_p(@path)
      @mutex = Mutex.new
      @frame_counts = {}
      @markers = {}
      @pending = 0
      @next_segment = 0
      @active_segment = nil
      @active_file = nil
      @cursor_segment = nil
      @cursor_index = 0
      recover
    end

    attr_reader :path

    # Number of records still waiting for delivery (excluding dead-lettered ones).
    def pending
      @mutex.synchronize { @pending }
    end

    def empty?
      pending.zero?
    end

    # Appends one record to the WAL. The call returns only after the frame is
    # visible on disk (the active segment is opened in sync mode).
    def push(bucket:, org:, precision:, line:)
      envelope = JSON.generate(b: bucket, o: org, p: precision, d: line)
      frame = "#{envelope.bytesize}:#{envelope}\n"

      @mutex.synchronize do
        rotate_segment if @active_segment.nil? || @frame_counts[@active_segment] >= @segment_size
        @active_file.write(frame)
        @frame_counts[@active_segment] += 1
        @pending += 1
      end
      nil
    end

    # Peeks at up to +limit+ deliverable records, oldest first, without
    # advancing the read cursor and skipping confirmed or dead-lettered frames.
    # The same batch is returned again until it is acknowledged or dead-lettered,
    # which is what makes a redelivery replay the exact same request body.
    def pop_batch(limit)
      @mutex.synchronize do
        entries = []
        each_pending_frame do |segment, index, envelope|
          entries << Entry.new(segment, index, envelope['b'], envelope['o'], envelope['p'], envelope['d'])
          break if entries.length >= limit
        end
        entries
      end
    end

    # Marks the records of a successfully delivered request as confirmed.
    # Segments whose frames are all confirmed are deleted immediately.
    def ack(entries)
      @mutex.synchronize do
        entries.group_by(&:segment).each do |segment, grouped|
          mark(segment, grouped.map(&:index), ACK_SUFFIX)
          @pending -= grouped.size
          delete_segment(segment) if fully_acked?(segment)
        end
        advance_cursor
      end
      nil
    end

    # Records that the server permanently rejected (non-retriable error). They
    # stay on disk for replay/inspection but are no longer delivered
    # automatically and no longer block queue draining.
    def dead_letter(entries)
      @mutex.synchronize do
        entries.group_by(&:segment).each do |segment, grouped|
          mark(segment, grouped.map(&:index), DLQ_SUFFIX)
          @pending -= grouped.size
        end
        advance_cursor
      end
      nil
    end

    def close
      @mutex.synchronize do
        @active_file&.close
        @active_file = nil
      end
      nil
    end

    # Removes an auto-created queue directory. Queues on a caller-provided path
    # are kept so their request bodies can be replayed and inspected.
    def cleanup!
      close
      FileUtils.remove_entry(@path) if @owned_path && File.directory?(@path)
      nil
    end

    # Parses every WAL segment on disk, including dead-lettered frames, so an
    # external replay can reconstruct the real request bodies.
    def self.replay(path)
      replayed = []
      Dir.glob(File.join(path, "*#{WAL_SUFFIX}")).sort.each do |segment|
        File.open(segment, 'r') do |file|
          each_frame(file) { |envelope| replayed << envelope }
        end
      end
      replayed
    end

    private

    def recover
      wal_files.each do |segment|
        count = 0
        File.open(segment, 'r') do |file|
          self.class.each_frame(file) { count += 1 }
        end
        @frame_counts[segment] = count
        acked = load_markers(segment, ACK_SUFFIX)
        dead = load_markers(segment, DLQ_SUFFIX)
        @markers[segment] = { ACK_SUFFIX => acked, DLQ_SUFFIX => dead }
        @pending += count - acked.size - dead.size
        id = File.basename(segment, WAL_SUFFIX).to_i
        @next_segment = id + 1 if id >= @next_segment
      end
      @cursor_segment = wal_files.first
      @cursor_index = 0
      open_active_segment unless wal_files.empty?
      advance_cursor
    end

    def rotate_segment
      @active_file&.close
      @active_segment = segment_path(@next_segment)
      @next_segment += 1
      @frame_counts[@active_segment] = 0
      @markers[@active_segment] = { ACK_SUFFIX => Set.new, DLQ_SUFFIX => Set.new }
      @active_file = File.open(@active_segment, 'a')
      @active_file.sync = true
    end

    def open_active_segment
      @active_segment = wal_files.last
      @active_file = File.open(@active_segment, 'a')
      @active_file.sync = true
    end

    def each_pending_frame
      files = wal_files
      start = @cursor_segment.nil? ? 0 : (files.index(@cursor_segment) || 0)
      files[start..-1].each do |segment|
        next unless File.exist?(segment)

        index = segment == @cursor_segment ? @cursor_index : 0
        File.open(segment, 'r') do |file|
          self.class.each_frame(file).with_index do |envelope, frame_index|
            next if frame_index < index
            next if resolved?(segment, frame_index)

            yield(segment, frame_index, envelope)
          end
        end
      end
    end

    # Moves the read cursor over frames already confirmed or dead-lettered so
    # the next peek starts at the oldest still-deliverable record.
    def advance_cursor
      files = wal_files
      if files.empty?
        @cursor_segment = nil
        @cursor_index = 0
        return
      end

      start = @cursor_segment.nil? ? 0 : (files.index(@cursor_segment) || 0)
      files[start..-1].each do |segment|
        next unless File.exist?(segment)

        File.open(segment, 'r') do |file|
          self.class.each_frame(file).with_index do |_, frame_index|
            unless resolved?(segment, frame_index)
              @cursor_segment = segment
              @cursor_index = frame_index
              return
            end
            @cursor_segment = segment
            @cursor_index = frame_index + 1
          end
        end
      end
    end

    def self.each_frame(file)
      return enum_for(:each_frame, file) unless block_given?

      until file.eof?
        header = file.gets(':')
        break if header.nil? || header.empty?
        size = Integer(header.chomp(':'), 10)
        envelope = file.read(size)
        break if envelope.nil? || envelope.bytesize != size
        break if file.read(1) != "\n"

        yield JSON.parse(envelope)
      end
    rescue ArgumentError, JSON::ParserError
      # A truncated tail from a crash mid-append ends the segment scan; the
      # frames before it are already durably stored and remain deliverable.
      nil
    end

    def mark(segment, indexes, suffix)
      @markers[segment] ||= { ACK_SUFFIX => Set.new, DLQ_SUFFIX => Set.new }
      @markers[segment][suffix].merge(indexes)
      File.write(marker_path(segment, suffix), @markers[segment][suffix].to_a.sort.join(','))
    end

    def resolved?(segment, index)
      marker_sets = @markers[segment]
      return false if marker_sets.nil?

      marker_sets[ACK_SUFFIX].include?(index) || marker_sets[DLQ_SUFFIX].include?(index)
    end

    def fully_acked?(segment)
      marker_sets = @markers[segment]
      return false if marker_sets.nil?

      # Dead-lettered frames must remain on disk for replay, so a segment is
      # removed only when every frame was acknowledged by the server.
      marker_sets[ACK_SUFFIX].size >= @frame_counts[segment]
    end

    def delete_segment(segment)
      FileUtils.rm_f(segment)
      FileUtils.rm_f(marker_path(segment, ACK_SUFFIX))
      FileUtils.rm_f(marker_path(segment, DLQ_SUFFIX))
      @frame_counts.delete(segment)
      @markers.delete(segment)
      if @cursor_segment == segment
        @cursor_segment = wal_files.first
        @cursor_index = 0
      end
      return unless @active_segment == segment

      @active_file&.close
      @active_file = nil
      @active_segment = nil
    end

    def load_markers(segment, suffix)
      path = marker_path(segment, suffix)
      return Set.new unless File.exist?(path)

      File.read(path).split(',').reject(&:empty?).map { |value| Integer(value, 10) }.to_set
    end

    def marker_path(segment, suffix)
      "#{segment}#{suffix}"
    end

    def segment_path(id)
      File.join(@path, "#{format(SEGMENT_FORMAT, id)}#{WAL_SUFFIX}")
    end

    def wal_files
      Dir.glob(File.join(@path, "*#{WAL_SUFFIX}")).sort
    end
  end
end
