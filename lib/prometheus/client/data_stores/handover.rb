# encoding: UTF-8

require 'fileutils'
require 'json'

module Prometheus
  module Client
    module DataStores
      # Handover coordinates an explicit hand-off of a DirectFileStore-backed
      # collection source from one worker process to another.
      #
      # It is opt-in: nothing changes for metrics or stores that never register a
      # handover. The DirectFileStore consults a registered Handover both when
      # writing observations (to stamp each observation with a monotonic sequence
      # number) and when aggregating files for export (to make sure the same
      # pending observation, which may live on disk in both the outgoing and the
      # incoming process files during the overlap, is only counted once).
      #
      # A handover record (the "handover note") holds, for one source:
      #
      #   * `source`            - an identifier for the collection source being
      #                           handed over.
      #   * `generation`        - a monotonically increasing handover generation
      #                           ("单调代号"). Every handshake bumps it.
      #   * `last_observation`  - the highest observation sequence number that
      #                           both sides have confirmed ("最后确认的原观测号").
      #   * `buckets`           - the histogram bucket layout in force when the
      #                           confirmed observations were recorded.
      #
      # The note is written atomically (temp file + rename) and read under a file
      # lock, so an export that races a handover always sees one coherent,
      # attested view: the bucket layout and the denominators can never come from
      # two different generations.
      class Handover
        class HandoverError < StandardError; end

        NOTE_FILE = "handover.json"
        # Marker written when a note is rotated to a new bucket layout. It keeps
        # the previous note (the "old cabinet"), so readers can tell which old
        # buckets are still reusable and which historical segment was never fully
        # handed over and therefore must stay pending.
        ROTATION_MARKER = "handover.rotated.json"

        attr_reader :dir

        def initialize(dir:)
          @dir = dir
          FileUtils.mkdir_p(dir)
          @lock = Monitor.new
        end

        # Registers a collection source and returns its first handover note.
        #
        # `buckets` is the histogram layout in force for this source. It is
        # recorded on every note, so exports can tell which old buckets are still
        # valid for the confirmed observations.
        def register(source, buckets: [])
          @lock.synchronize do
            notes = read_notes
            raise HandoverError, "source already registered: #{source}" if notes.key?(source.to_s)

            notes[source.to_s] = build_note(
              source: source,
              generation: 0,
              last_observation: 0,
              buckets: buckets,
            )
            write_notes(notes)
            notes[source.to_s]
          end
        end

        # Records that observations up to `last_observation` are now confirmed by
        # both sides, without starting a new handover generation. This is the
        # "确认" step used while both workers are still running: it advances the
        # boundary an export reuses from the outgoing worker, while leaving the
        # generation unchanged.
        def confirm(source, last_observation:, buckets: nil)
          @lock.synchronize do
            notes = read_notes
            note = fetch_note(notes, source)
            update_confirmed_boundary(notes, note, source, last_observation, buckets)
          end
        end

        # Performs a handshake: bumps the handover generation for `source`,
        # recording the sequence number of the last observation both sides have
        # confirmed and the bucket layout in force for those observations.
        #
        # Returns the new note. The incoming worker starts writing observations
        # above `last_observation`, so anything up to and including it is only
        # ever read from the outgoing side.
        def handover(source, last_observation:, buckets: nil)
          @lock.synchronize do
            notes = read_notes
            note = fetch_note(notes, source)
            update_confirmed_boundary(notes, note, source, last_observation, buckets)
            note = notes[source.to_s]
            notes[source.to_s] = note.merge("generation" => note["generation"] + 1)
            write_notes(notes)
            notes[source.to_s]
          end
        end

        # Rotates the handover state to a fresh generation with a new bucket
        # layout, after the same PID restarts with a new "certificate".
        #
        # Observations recorded under the old layout that were never fully handed
        # over are deliberately NOT re-bucketed: there is no way to know which
        # new bucket an unknown historical segment belongs to. The new note keeps
        # `last_observation` at the already-confirmed boundary and starts a new
        # bucket layout, so the old, unconfirmed segment stays pending rather than
        # being filled in against the new boundaries.
        def rotate(source, buckets:)
          @lock.synchronize do
            notes = read_notes
            note = fetch_note(notes, source)

            write_rotation(source: source, previous_note: note)
            notes[source.to_s] = build_note(
              source: source,
              generation: note["generation"] + 1,
              last_observation: note["last_observation"],
              buckets: normalize_buckets(buckets),
            )
            write_notes(notes)
            notes[source.to_s]
          end
        end

        def note_for(source)
          @lock.synchronize { read_notes[source.to_s] }
        end

        def registered?(source)
          @lock.synchronize { read_notes.key?(source.to_s) }
        end

        # Returns the note stored in the rotation marker for a source that
        # restarted under a new layout, or nil if it never rotated. This is the
        # record of which old buckets a reader is allowed to reuse.
        def previous_note_for(source)
          @lock.synchronize do
            marker = read_rotation
            marker && marker[source.to_s]
          end
        end

        # Reads every current handover note in one locked, consistent snapshot.
        # DirectFileStore uses this as its single attested collection view: an
        # export reads the notes once and dedupes all files against them, so
        # buckets and denominators always come from the same generation.
        def snapshot
          @lock.synchronize { read_notes.dup }
        end

        def note_path
          File.join(@dir, NOTE_FILE)
        end

        def rotation_marker_path
          File.join(@dir, ROTATION_MARKER)
        end

        private

        def update_confirmed_boundary(notes, note, source, last_observation, buckets)
          previous = note["last_observation"]
          if last_observation < previous
            raise HandoverError,
                  "last_observation cannot move backwards (#{last_observation} < #{previous})"
          end

          notes[source.to_s] = note.merge(
            "last_observation" => Integer(last_observation),
            "buckets" => buckets.nil? ? note["buckets"] : normalize_buckets(buckets),
          )
          write_notes(notes)
          notes[source.to_s]
        end

        def build_note(source:, generation:, last_observation:, buckets:)
          {
            "source" => source.to_s,
            "generation" => Integer(generation),
            "last_observation" => Integer(last_observation),
            "buckets" => normalize_buckets(buckets),
          }
        end

        def normalize_buckets(buckets)
          Array(buckets).map { |bound| Float(bound) }
        end

        def fetch_note(notes, source)
          notes.fetch(source.to_s) do
            raise HandoverError, "unknown handover source: #{source}"
          end
        end

        def read_notes
          return {} unless File.exist?(note_path)

          with_note_lock do
            return {} unless File.exist?(note_path)

            JSON.parse(File.read(note_path))
          end
        rescue JSON::ParserError
          {}
        end

        def write_notes(notes)
          with_note_lock do
            tmp = "#{note_path}.#{Process.pid}.#{Thread.current.object_id}.tmp"
            File.write(tmp, JSON.pretty_generate(notes))
            File.rename(tmp, note_path)
          end
        end

        def read_rotation
          return nil unless File.exist?(rotation_marker_path)

          with_note_lock do
            return nil unless File.exist?(rotation_marker_path)

            JSON.parse(File.read(rotation_marker_path))
          end
        rescue JSON::ParserError
          nil
        end

        def write_rotation(source:, previous_note:)
          marker = read_rotation || {}
          marker[source.to_s] = previous_note
          with_note_lock do
            tmp = "#{rotation_marker_path}.#{Process.pid}.#{Thread.current.object_id}.tmp"
            File.write(tmp, JSON.pretty_generate(marker))
            File.rename(tmp, rotation_marker_path)
          end
        end

        def with_note_lock
          File.open(lock_path, File::RDWR | File::CREAT, 0o644) do |lock_file|
            lock_file.flock(File::LOCK_EX)
            yield
          ensure
            lock_file.flock(File::LOCK_UN)
          end
        end

        def lock_path
          "#{note_path}.lock"
        end
      end
    end
  end
end
