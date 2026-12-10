require "json"
require "digest"
require "fileutils"
require_relative "manifest"
require_relative "consolidator"

module MessagePack
  module Archive
    # Builds a signed manifest around real volume files. This is intended for
    # operators preparing a hand-off and for tests; production manifests are
    # signed by the handing-over party.
    class ManifestBuilder
      def initialize
        @formats = {}
        @materials = {}
        @volumes = []
        @direction = "preserve-canonical-order"
        @capacity_bytes = nil
        @max_frame_bytes = nil
      end

      attr_accessor :direction, :capacity_bytes, :max_frame_bytes

      def format(name, definition)
        @formats[name] = definition
        self
      end

      def material(id, allowed_types: nil, allowed_formats: nil, retention: false, description: nil)
        @materials[id] = {
          "allowed_types" => allowed_types,
          "allowed_formats" => allowed_formats,
          "retention" => retention,
          "description" => description
        }.compact
        self
      end

      # registrations: { source_type_integer_or_string => {"material"=>id, "format"=>name, "label"=>...} }
      def volume(id, path, registrations, capacity_bytes: nil, max_frame_bytes: nil, frozen: {})
        bytes = File.binread(path)
        frames = FrameReader.scan(bytes)
        frame_definitions = frames.map do |frame|
          definition = {
            "ordinal" => frame.ordinal,
            "offset" => frame.offset,
            "length" => frame.length,
            "sha256" => Digest::SHA256.hexdigest(frame.bytes)
          }
          if frozen.key?(frame.ordinal)
            paths = Array(frozen[frame.ordinal])
            definition["frozen"] = true if paths.empty?
            definition["frozen_paths"] = paths unless paths.empty?
          end
          definition
        end

        @volumes << {
          "id" => id,
          "path" => File.expand_path(path),
          "bytes" => bytes.bytesize,
          "sha256" => Digest::SHA256.hexdigest(bytes),
          "capacity_bytes" => capacity_bytes || bytes.bytesize,
          "max_frame_bytes" => max_frame_bytes,
          "frames" => frame_definitions,
          "registrations" => registrations.each_with_object({}) do |(type, definition), result|
            result[type.to_s] = definition
          end
        }.compact
        self
      end

      def document
        document = {
          "formats" => @formats,
          "direction" => @direction,
          "capacity_bytes" => @capacity_bytes,
          "max_frame_bytes" => @max_frame_bytes,
          "materials" => @materials,
          "volumes" => @volumes
        }.compact
        document
      end

      def build(sign: true)
        document = self.document
        document["signoff"] = {
          "algorithm" => "sha256",
          "scope" => "manifest-without-signoff",
          "sha256" => Manifest.sign(document)
        } if sign
        document
      end

      def write(path, sign: true)
        document = build(sign: sign)
        FileUtils.mkdir_p(File.dirname(path))
        File.binwrite(path, JSON.pretty_generate(document) + "\n")
        path
      end
    end
  end
end
