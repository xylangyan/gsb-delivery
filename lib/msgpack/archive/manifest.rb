require "json"
require "digest"
require_relative "frame_reader"
require_relative "payload_format"

module MessagePack
  module Archive
    class ManifestError < StandardError
      attr_reader :details

      def initialize(message, details = {})
        @details = details
        super(message)
      end
    end

    Material = Struct.new(
      :id, :retention, :allowed_types, :allowed_formats, :description,
      keyword_init: true
    )

    Registration = Struct.new(
      :source_type, :material, :format, :retention, :label, keyword_init: true
    ) do
      def retention?
        !!retention
      end
    end

    FrameEntry = Struct.new(
      :ordinal, :offset, :length, :sha256, :frozen, :frozen_paths, :bytes, :node,
      keyword_init: true
    )

    Volume = Struct.new(
      :id, :path, :bytes, :sha256, :capacity_bytes, :max_frame_bytes,
      :frames, :registrations, keyword_init: true
    )

    class Manifest
      DEFAULT_ALLOWED_FORMATS = %w[count8be count16be count32be].freeze
      RESERVED_TYPES = [-1].freeze

      attr_reader :path, :root, :materials, :volumes, :formats, :capacity_bytes,
                  :max_frame_bytes, :signature, :raw, :reserved_types,
                  :retained_type_uses

      def self.load(path)
        new(path)
      end

      def self.canonical_json(value)
        canonical = lambda do |item|
          case item
          when Hash
            item.keys.sort_by(&:to_s).each_with_object({}) do |key, result|
              result[key] = canonical.call(item[key])
            end
          when Array
            item.map { |child| canonical.call(child) }
          else
            item
          end
        end
        JSON.generate(canonical.call(value))
      end

      def self.digest(value)
        Digest::SHA256.hexdigest(canonical_json(value))
      end

      def self.sign(document)
        document = document.reject { |key, _| key.to_s == "signoff" }
        digest(document)
      end

      def initialize(path)
        @path = File.expand_path(path)
        @root = File.dirname(@path)
        begin
          @raw = JSON.parse(File.binread(@path))
        rescue Errno::ENOENT
          raise ManifestError.new("manifest not found: #{@path}", path: @path)
        rescue JSON::ParserError => error
          raise ManifestError.new("manifest is not valid JSON: #{error.message}", path: @path)
        end

        load_formats
        load_plan_defaults
        load_materials
        load_volumes
        verify_signoff
      rescue ManifestError
        raise
      rescue StandardError => error
        raise ManifestError.new("manifest could not be loaded: #{error.message}", path: @path)
      end

      def material(id)
        @materials.fetch(id) do
          raise ManifestError.new("material #{id.inspect} is not registered in the manifest", material: id)
        end
      end

      def volume(id)
        @volumes.find { |candidate| candidate.id == id } or
          raise ManifestError.new("volume #{id.inspect} is not registered in the manifest", volume: id)
      end

      def format(name)
        @formats.fetch(name) do
          raise ManifestError.new("payload format #{name.inspect} is not defined", format: name)
        end
      end

      def signed_bytes
        JSON.parse(self.class.canonical_json(@raw.reject { |key, _| key.to_s == "signoff" }))
      end

      private

      def load_formats
        definitions = @raw.fetch("formats", {})
        unless definitions.is_a?(Hash)
          raise ManifestError.new("manifest formats must be an object", formats: definitions)
        end
        @formats = PayloadFormat.build(definitions)
      rescue PayloadFormatError => error
        raise ManifestError.new(error.message, formats: error.message)
      end

      def load_plan_defaults
        @capacity_bytes = integer_or_nil(@raw["capacity_bytes"], "capacity_bytes")
        @max_frame_bytes = integer_or_nil(@raw["max_frame_bytes"], "max_frame_bytes")
        raise ManifestError.new("capacity_bytes must be positive", capacity_bytes: @capacity_bytes) if @capacity_bytes && @capacity_bytes <= 0
        raise ManifestError.new("max_frame_bytes must be positive", max_frame_bytes: @max_frame_bytes) if @max_frame_bytes && @max_frame_bytes <= 0
      end

      def load_materials
        entries = @raw.fetch("materials")
        unless entries.is_a?(Hash) && !entries.empty?
          raise ManifestError.new("manifest materials must be a non-empty object", materials: entries)
        end

        @materials = {}
        entries.each do |id, definition|
          unless definition.is_a?(Hash)
            raise ManifestError.new("material #{id} must be an object", material: id)
          end
          retention = !!definition.fetch("retention", false)
          allowed_types = Array(definition.fetch("allowed_types", @raw.fetch("allowed_target_types", default_types)))
          allowed_formats = Array(definition.fetch("allowed_formats", @raw.fetch("allowed_target_formats", DEFAULT_ALLOWED_FORMATS)))

          allowed_types.each do |type|
            unless valid_type?(type)
              raise ManifestError.new("material #{id} has invalid target type #{type.inspect}", material: id, type: type)
            end
          end
          allowed_formats.each do |format|
            unless @formats.key?(format)
              raise ManifestError.new("material #{id} uses undefined payload format #{format.inspect}", material: id, format: format)
            end
          end

          if allowed_types.empty?
            raise ManifestError.new("material #{id} has no allowed target types", material: id)
          end
          if !retention && allowed_formats.empty?
            raise ManifestError.new("material #{id} has no allowed target payload formats", material: id)
          end

          @materials[id] = Material.new(
            id: id,
            retention: retention,
            allowed_types: allowed_types.uniq,
            allowed_formats: allowed_formats.uniq,
            description: definition["description"]
          )
        end

        if @materials.values.count(&:retention) >= 1 && @materials.values.all?(&:retention)
          raise ManifestError.new("at least one material must have a formal target registration", materials: @materials.keys)
        end
      end

      def load_volumes
        entries = @raw.fetch("volumes")
        unless entries.is_a?(Array) && !entries.empty?
          raise ManifestError.new("manifest volumes must be a non-empty array", volumes: entries)
        end

        @volumes = entries.map { |definition| build_volume(definition) }
        ids = @volumes.map(&:id)
        raise ManifestError.new("volume ids must be unique", volumes: ids) unless ids.uniq.length == ids.length

        retained_types = @volumes.flat_map do |volume|
          volume.registrations.values.select(&:retention?).map { |registration| [volume.id, registration.source_type] }
        end
        @retained_type_uses = retained_types
        @reserved_types = retained_types.map { |_volume, type| type }.uniq

        @volumes.each do |volume|
          volume.frames.each do |frame|
            if frame.offset + frame.length > volume.bytes.bytesize
              raise ManifestError.new(
                "frame #{frame.ordinal} of volume #{volume.id} exceeds signed volume bytes",
                volume: volume.id, frame: frame.ordinal, offset: frame.offset,
                length: frame.length, bytes: volume.bytes.bytesize
              )
            end
            next if frame.frozen_paths.empty?

            frame.frozen_paths.each do |path|
              node = NodePath.resolve(frame.node, path)
              unless node
                raise ManifestError.new(
                  "frame #{frame.ordinal} of volume #{volume.id} has a frozen path that does not reopen",
                  volume: volume.id, frame: frame.ordinal, path: path
                )
              end
            end
          end
        end
      end

      def build_volume(definition)
        unless definition.is_a?(Hash)
          raise ManifestError.new("every volume must be an object", volume: definition)
        end
        id = definition.fetch("id")
        signed_path = definition.fetch("path")
        full_path = File.expand_path(signed_path, @root)
        begin
          bytes = File.binread(full_path)
        rescue Errno::ENOENT
          raise ManifestError.new("volume #{id} file not found", volume: id, path: full_path)
        end

        signed_size = integer_or_nil(definition["bytes"], "volumes[#{id}].bytes")
        unless signed_size == bytes.bytesize
          raise ManifestError.new(
            "volume #{id} actual byte count does not match the signed byte count",
            volume: id, signed_bytes: signed_size, actual_bytes: bytes.bytesize
          )
        end
        signed_sha = definition["sha256"]
        actual_sha = Digest::SHA256.hexdigest(bytes)
        unless signed_sha == actual_sha
          raise ManifestError.new(
            "volume #{id} actual SHA-256 does not match the signed digest",
            volume: id, signed_sha256: signed_sha, actual_sha256: actual_sha
          )
        end

        capacity = integer_or_nil(definition["capacity_bytes"], "volumes[#{id}].capacity_bytes") || @capacity_bytes
        raise ManifestError.new("volume #{id} must have a positive capacity", volume: id) unless capacity && capacity > 0
        if capacity < bytes.bytesize
          raise ManifestError.new(
            "signed capacity of volume #{id} is smaller than its existing bytes",
            volume: id, capacity_bytes: capacity, bytes: bytes.bytesize
          )
        end
        max_frame = integer_or_nil(definition["max_frame_bytes"], "volumes[#{id}].max_frame_bytes") || @max_frame_bytes

        frames = verify_frames(id, definition.fetch("frames"), bytes)
        registrations = build_registrations(id, definition.fetch("registrations"))
        verify_frame_registration_coverage(id, frames, registrations)

        Volume.new(
          id: id, path: full_path, bytes: bytes, sha256: actual_sha,
          capacity_bytes: capacity, max_frame_bytes: max_frame,
          frames: frames, registrations: registrations
        )
      end

      def verify_frames(id, entries, bytes)
        unless entries.is_a?(Array) && !entries.empty?
          raise ManifestError.new("volume #{id} must declare frame boundaries", volume: id)
        end

        frames = []
        expected_offset = 0
        entries.each_with_index do |definition, index|
          unless definition.is_a?(Hash)
            raise ManifestError.new("frame #{index} of volume #{id} must be an object", volume: id, frame: index)
          end
          ordinal = definition.fetch("ordinal", index)
          offset = Integer(definition.fetch("offset"))
          length = Integer(definition.fetch("length"))
          if ordinal != index
            raise ManifestError.new(
              "frame order is not contiguous in volume #{id}",
              volume: id, expected: index, signed: ordinal
            )
          end
          if offset != expected_offset
            raise ManifestError.new(
              "frame #{ordinal} of volume #{id} does not start at the signed boundary",
              volume: id, frame: ordinal, expected_offset: expected_offset, signed_offset: offset
            )
          end
          if length <= 0
            raise ManifestError.new("frame #{ordinal} of volume #{id} has no bytes", volume: id, frame: ordinal)
          end
          signed_sha = definition["sha256"]
          frame_bytes = bytes.byteslice(offset, length)
          actual_sha = Digest::SHA256.hexdigest(frame_bytes)
          if signed_sha && signed_sha != actual_sha
            raise ManifestError.new(
              "frame #{ordinal} of volume #{id} bytes do not match the signed frame digest",
              volume: id, frame: ordinal, signed_sha256: signed_sha, actual_sha256: actual_sha
            )
          end
          begin
            node, consumed = FrameReader.parse_value(bytes, offset)
            if consumed - offset != length
              raise FrameFormatError.new(
                "frame #{ordinal} of volume #{id} does not end at the signed boundary",
                offset
              )
            end
            if frame_bytes != node.full_bytes
              raise FrameFormatError.new(
                "frame #{ordinal} of volume #{id} was not preserved byte-for-byte while parsing",
                offset
              )
            end
          rescue FrameFormatError => error
            raise ManifestError.new(
              "frame #{ordinal} of volume #{id} cannot be reopened from its signed bytes: #{error.message}",
              volume: id, frame: ordinal, offset: offset, length: length
            )
          end

          frozen_paths = Array(definition.fetch("frozen_paths", []))
          resolved = push_frozen_paths(node, frozen_paths)
          unless resolved
            raise ManifestError.new(
              "frame #{ordinal} of volume #{id} has a frozen path that does not resolve to an extension",
              volume: id, frame: ordinal, frozen_paths: frozen_paths
            )
          end
          frozen_paths = resolved
          frames << FrameEntry.new(
            ordinal: ordinal, offset: offset, length: length, sha256: actual_sha,
            frozen: !!definition.fetch("frozen", false) || !frozen_paths.empty?,
            frozen_paths: frozen_paths, bytes: frame_bytes, node: node
          )
          expected_offset = offset + length
        end

        unless expected_offset == bytes.bytesize
          raise ManifestError.new(
            "signed frame boundaries of volume #{id} do not cover the whole volume",
            volume: id, covered_bytes: expected_offset, actual_bytes: bytes.bytesize
          )
        end

        frames
      end

      def build_registrations(id, entries)
        unless entries.is_a?(Hash)
          raise ManifestError.new("volume #{id} old registrations must be an object", volume: id)
        end
        registrations = {}
        entries.each do |source_type_text, definition|
          source_type = Integer(source_type_text)
          unless valid_type?(source_type)
            raise ManifestError.new(
              "volume #{id} has invalid source type #{source_type_text}",
              volume: id, source_type: source_type_text
            )
          end
          unless definition.is_a?(Hash)
            raise ManifestError.new(
              "registration #{source_type_text} of volume #{id} must be an object",
              volume: id, source_type: source_type
            )
          end
          material_id = definition.fetch("material")
          material = material(material_id)
          format_name = definition["format"]
          if format_name
            format(format_name)
          elsif !material.retention
            raise ManifestError.new(
              "registration #{source_type_text} of volume #{id} has no payload format",
              volume: id, source_type: source_type, material: material_id
            )
          end
          if material.retention && format_name
            raise ManifestError.new(
              "retained material #{material_id} must keep its original payload without a target format",
              volume: id, source_type: source_type, material: material_id
            )
          end
          label = definition["label"]
          if material.retention && label.nil?
            raise ManifestError.new(
              "retained registration #{source_type_text} of volume #{id} must record its original label",
              volume: id, source_type: source_type, material: material_id
            )
          end
          registrations[source_type] = Registration.new(
            source_type: source_type, material: material_id, format: format_name,
            retention: material.retention, label: label
          )
        end
        registrations
      end

      def verify_frame_registration_coverage(id, frames, registrations)
        frames.each do |frame|
          frame.node.walk do |node, path|
            next unless node.is_a?(ExtNode)

            registration = registrations[node.ext_type]
            unless registration
              raise ManifestError.new(
                "volume #{id} frame #{frame.ordinal} contains source type #{node.ext_type} with no old registration",
                volume: id, frame: frame.ordinal, path: path, source_type: node.ext_type
              )
            end
          end
        end
      end

      def verify_signoff
        signed = @raw["signoff"]
        unless signed.is_a?(Hash)
          raise ManifestError.new("manifest has no sign-off", path: @path)
        end
        @signature = signed.fetch("sha256")
        @signature_scope = signed.fetch("scope", "manifest-without-signoff")
        expected = self.class.sign(@raw)
        unless @signature == expected
          raise ManifestError.new(
            "manifest sign-off does not match the signed frame boundaries and registrations",
            path: @path, signed_sha256: @signature, actual_sha256: expected
          )
        end
      end

      def push_frozen_paths(node, paths)
        declared = paths.map { |path| normalize_path(path) }
        declared.each do |path|
          current = node
          path.each do |index|
            return nil unless current.respond_to?(:children)
            return nil unless index.is_a?(Integer) && index >= 0 && index < current.children.length
            current = current.children[index]
            return nil if current.nil?
          end
          return nil unless current.is_a?(ExtNode)
        end
        declared
      end

      def normalize_path(path)
        case path
        when Integer
          [path]
        when String
          path.split("/").reject(&:empty?).map { |part| part.match?(/\A-?\d+\z/) ? part.to_i : part }
        when Array
          path.map { |part| part.is_a?(String) && part.match?(/\A-?\d+\z/) ? part.to_i : part }
        else
          raise ManifestError.new("frozen path must be an integer, string or array", path: path)
        end
      end


      def default_types
        types = (-128..127).to_a - RESERVED_TYPES
        types
      end

      def valid_type?(type)
        type.is_a?(Integer) && type >= -128 && type <= 127
      end

      def integer_or_nil(value, name)
        return nil if value.nil?
        Integer(value)
      rescue ArgumentError, TypeError
        raise ManifestError.new("#{name} must be an integer", field: name, value: value)
      end
    end
  end
end
