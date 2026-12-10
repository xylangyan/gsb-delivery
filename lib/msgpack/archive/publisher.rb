require "json"
require "fileutils"
require "digest"
require "securerandom"
require "time"
require_relative "registry"

module MessagePack
  module Archive
    # Writes a deliverable without ever replacing the previously accepted
    # release in place. Every release is staged and verified before it becomes
    # visible. Conflict reports are written separately and never remove or
    # overwrite an existing release.
    class Publisher
      def initialize(manifest, deliverable)
        unless deliverable.is_a?(Deliverable)
          raise ConsolidationError.new("a publishable deliverable is required")
        end

        @manifest = manifest
        @deliverable = deliverable
        @registry = FormalRegistry.from(deliverable, manifest)
      end

      attr_reader :registry

      def publish(destination)
        destination = File.expand_path(destination)
        release = release_name
        staging = File.join(destination, ".staging-#{release}-#{SecureRandom.hex(4)}")
        final = File.join(destination, release)

        FileUtils.mkdir_p(destination)
        begin
          prepare(staging)
          verify(staging)
          FileUtils.mv(staging, final)
          update_latest(final)
          release
        rescue StandardError
          FileUtils.rm_rf(staging) if File.exist?(staging)
          raise
        ensure
          FileUtils.rm_rf(staging) if File.exist?(staging)
        end
      end

      def self.write_conflict(destination, manifest, report)
        destination = File.expand_path(destination)
        directory = File.join(destination, "reports")
        FileUtils.mkdir_p(directory)
        path = File.join(directory, "conflict-#{::Time.now.utc.strftime('%Y%m%dT%H%M%SZ')}-#{SecureRandom.hex(3)}.json")
        payload = {
          "status" => "conflict",
          "manifest" => manifest.path,
          "manifest_sha256" => Digest::SHA256.file(manifest.path).hexdigest,
          "signoff" => manifest.signature,
          "kind" => report.kind,
          "direction" => report.direction,
          "message" => "capacity, field range, sign-off or freeze rules cannot be satisfied together; no volume was written",
          "conflicts" => report.conflicts,
          "previous_release" => "untouched; an existing release can still be reopened"
        }
        File.binwrite(path, JSON.pretty_generate(payload))
        path
      end

      private

      def release_name
        "release-#{::Time.now.utc.strftime('%Y%m%dT%H%M%SZ')}-#{SecureRandom.hex(3)}"
      end

      def prepare(staging)
        FileUtils.mkdir_p(staging)
        @deliverable.volumes.each do |volume_id, bytes|
          File.binwrite(File.join(staging, "#{volume_id}.msgpack"), bytes)
        end

        @deliverable.retained.each do |record|
          relative = @registry.retained_payload_path(record)
          path = File.join(staging, relative)
          FileUtils.mkdir_p(File.dirname(path))
          File.binwrite(path, record.original_payload)
        end

        File.binwrite(
          File.join(staging, "registry.json"),
          JSON.pretty_generate(@registry.to_h)
        )
        File.binwrite(
          File.join(staging, "manifest.signed.json"),
          JSON.pretty_generate(@manifest.signed_bytes)
        )
      end

      def verify(staging)
        @deliverable.volumes.each do |volume_id, bytes|
          volume = @manifest.volume(volume_id)
          if bytes.bytesize > volume.capacity_bytes
            raise ConsolidationError.new(
              "staged volume exceeds signed capacity",
              volume: volume_id, bytes: bytes.bytesize, capacity: volume.capacity_bytes
            )
          end

          frames = FrameReader.scan(bytes)
          if frames.length != volume.frames.length
            raise ConsolidationError.new(
              "staged volume does not preserve the number of original frames",
              volume: volume_id, expected: volume.frames.length, actual: frames.length
            )
          end

          frames.each do |frame|
            if volume.max_frame_bytes && frame.length > volume.max_frame_bytes
              raise ConsolidationError.new(
                "staged frame exceeds signed frame limit",
                volume: volume_id, frame: frame.ordinal, bytes: frame.length,
                max_frame_bytes: volume.max_frame_bytes
              )
            end
            begin
              node = frame.node
              node.walk do |child, _path|
                next unless child.is_a?(ExtNode)

                    next if @manifest.reserved_types.include?(child.ext_type)
                next if @registry.entries.key?(child.ext_type)

                raise ConsolidationError.new(
                  "staged volume has an extension outside the formal registry",
                  volume: volume_id, frame: frame.ordinal, type: child.ext_type
                )
              end
            rescue FrameFormatError => error
              raise ConsolidationError.new(
                "staged volume cannot be reopened",
                volume: volume_id, frame: frame.ordinal, message: error.message
              )
            end
          end

          expected = @registry.frames.select { |record| record.volume == volume_id }
          expected.each do |record|
            frame = frames[record.ordinal]
            if frame.nil? || Digest::SHA256.hexdigest(frame.bytes) != record.sha256
              raise ConsolidationError.new(
                "staged frame identity does not match the planned inventory",
                volume: volume_id, frame: record.ordinal
              )
            end
          end
          verify_retained(volume_id, frames)
        end
      end

      def verify_retained(volume_id, frames)
        @deliverable.retained.each do |record|
          next unless record.volume == volume_id

          expected_frame = @deliverable.frames.find do |candidate|
            candidate.volume == volume_id && candidate.original_ordinal == record.frame
          end
          frame = frames[expected_frame.ordinal] if expected_frame
          if frame.nil?
            raise ConsolidationError.new("retained frame is missing", volume: volume_id, frame: record.frame)
          end
          payload = NodePath.ext_payload(frame.node, record.path)
          unless payload
            raise ConsolidationError.new(
              "retained original could not be reopened", volume: volume_id,
              frame: record.frame, path: record.path
            )
          end
          unless Digest::SHA256.hexdigest(payload) == record.original_payload_sha256
            raise ConsolidationError.new(
              "retained original payload changed", volume: volume_id,
              frame: record.frame, path: record.path
            )
          end
        end
      end

      def update_latest(final)
        latest = File.join(File.dirname(final), "latest.json")
        File.binwrite(
          latest,
          JSON.pretty_generate(
            "release" => File.basename(final),
            "published_at" => ::Time.now.utc.iso8601,
            "volumes" => @deliverable.volumes.transform_values { |bytes| Digest::SHA256.hexdigest(bytes) }
          )
        )
      end
    end

    # Reads one published release using only the formal registry; this is the
    # new terminal's single-registration read path.
    class ReleaseReader
      Frame = Struct.new(
        :volume, :ordinal, :original_ordinal, :offset, :length,
        :original_offset, :original_length, :value, keyword_init: true
      )

      attr_reader :directory, :registry, :metadata

      def initialize(directory, manifest)
        @directory = File.expand_path(directory)
        @metadata = JSON.parse(File.binread(File.join(@directory, "registry.json")))
        @manifest = manifest

        retained = @metadata.fetch("retained").map do |entry|
          RetainedEntry.new(
            volume: entry.fetch("volume"),
            frame: entry.fetch("frame"),
            offset: entry.fetch("offset"),
            path: entry.fetch("path"),
            original_type: entry.fetch("original_type"),
            original_label: entry["original_label"],
            original_payload: File.binread(
              File.join(@directory, entry.fetch("original_payload_file"))
            ),
            original_payload_sha256: entry.fetch("original_payload_sha256"),
            original_frame_sha256: entry.fetch("original_frame_sha256")
          )
        end

        @registry = FormalRegistry.new(
          @metadata.fetch("materials").each_with_object({}) do |entry, assignment|
            assignment[entry.fetch("material")] = {
              type: entry.fetch("type"),
              format: entry.fetch("format")
            }
          end,
          manifest,
          retained,
          frames: [],
          direction: @metadata.dig("manifest", "direction")
        )
      end

      def read_volumes
        files = Dir.children(@directory).select { |name| name.end_with?(".msgpack") }.sort
        files.flat_map do |name|
          volume_id = name.delete_suffix(".msgpack")
          bytes = File.binread(File.join(@directory, name))
          frames = FrameReader.scan(bytes)
          unless @manifest.volumes.any? { |volume| volume.id == volume_id }
            raise RegistryError.new("release contains an unsigned volume", volume: volume_id)
          end

          inventory = @metadata.fetch("frames").select { |entry| entry["volume"] == volume_id }
          unless inventory.length == frames.length
            raise RegistryError.new(
              "release frame inventory does not match the volume",
              volume: volume_id, expected: inventory.length, actual: frames.length
            )
          end

          frames.map do |frame|
            entry = inventory.find { |candidate| candidate["ordinal"] == frame.ordinal }
            if entry.nil?
              raise RegistryError.new(
                "release frame is not listed in its signed inventory",
                volume: volume_id, frame: frame.ordinal
              )
            end
            if Digest::SHA256.hexdigest(frame.bytes) != entry["sha256"]
              raise RegistryError.new(
                "release frame bytes changed after signing",
                volume: volume_id, frame: frame.ordinal
              )
            end

            Frame.new(
              volume: volume_id, ordinal: frame.ordinal,
              original_ordinal: entry["original_ordinal"],
              offset: frame.offset, length: frame.length,
              original_offset: entry["original_offset"],
              original_length: entry["original_length"],
              value: @registry.read(frame.bytes)
            )
          end
        end
      end
    end
  end
end
