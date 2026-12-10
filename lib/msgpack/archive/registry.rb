require_relative "consolidator"

module MessagePack
  module Archive
    class RegistryError < StandardError
      attr_reader :details

      def initialize(message, details = {})
        @details = details
        super(message)
      end
    end

    # The single formal registration a new terminal can load. It is derived
    # from the chosen assignment, never from the old per-volume registrations.
    class FormalRegistry
      Entry = Struct.new(
        :material, :type, :format, :description, :retention, keyword_init: true
      )

      attr_reader :entries, :manifest

      def self.from(deliverable, manifest)
        new(deliverable.registry, manifest, deliverable.retained,
            frames: deliverable.frames, direction: deliverable.direction)
      end

      def initialize(assignment, manifest, retained = [], frames: nil, direction: nil)
        @assignment = assignment
        @manifest = manifest
        @retained = retained
        @frames = frames || retained.map do |record|
          FrameRecord.new(
            volume: record.volume, ordinal: record.frame,
            original_ordinal: record.frame, offset: record.offset,
            length: 0, original_offset: record.offset, original_length: 0,
            original_sha256: record.original_frame_sha256,
            sha256: record.original_frame_sha256, changed: false
          )
        end
        @direction = direction
        @entries = build_entries
        validate!
      end

      attr_reader :frames

      def entry_for(type)
        @entries.fetch(type) do
          raise RegistryError.new("extension type #{type} is not in the formal registry", type: type)
        end
      end

      def formal_entries
        @entries.values.reject(&:retention)
      end

      def retained_entries
        @entries.values.select(&:retention)
      end

      def to_h
        {
          "manifest" => {
            "path" => @manifest.path,
            "signoff_sha256" => @manifest.signature,
            "direction" => @direction
          },
          "materials" => formal_entries.map do |entry|
            {
              "material" => entry.material,
              "type" => entry.type,
              "format" => entry.format,
              "description" => entry.description
            }
          end,
          "frames" => @frames.map do |frame|
            {
              "volume" => frame.volume,
              "ordinal" => frame.ordinal,
              "original_ordinal" => frame.original_ordinal,
              "offset" => frame.offset,
              "length" => frame.length,
              "original_offset" => frame.original_offset,
              "original_length" => frame.original_length,
              "original_sha256" => frame.original_sha256,
              "sha256" => frame.sha256,
              "changed" => frame.changed
            }
          end,
          "retained" => @retained.map do |record|
            {
              "material" => @manifest.volume(record.volume).registrations.fetch(record.original_type).material,
              "volume" => record.volume,
              "frame" => record.frame,
              "offset" => record.offset,
              "path" => record.path,
              "original_type" => record.original_type,
              "original_label" => record.original_label,
              "original_payload_sha256" => record.original_payload_sha256,
              "original_frame_sha256" => record.original_frame_sha256,
              "original_payload_file" => retained_payload_path(record)
            }
          end
        }
      end

      def retained_payload_path(record)
        "retained/#{record.volume}-frame#{record.frame}-path#{record.path.join('_')}.bin"
      end

      # Converts the formal registry into a MessagePack::Factory that only
      # installs unpackers: packing ordinary integers must not be hijacked by
      # an extension registration for the Integer class.
      def factory
        require "msgpack"
        factory = MessagePack::Factory.new
        formal_entries.each do |entry|
          format = @manifest.format(entry.format)
          factory.register_type(
            entry.type,
            Integer,
            packer: nil,
            unpacker: lambda do |payload|
              format.decode(payload)
            rescue PayloadFormatError => error
              raise RegistryError.new(
                "registered material #{entry.material} could not decode its payload: #{error.message}",
                material: entry.material, type: entry.type, format: entry.format
              )
            end
          )
        end
        @manifest.reserved_types.each do |type|
          factory.register_type(
            type,
            Integer,
            packer: nil,
            unpacker: lambda do |payload|
              MessagePack::ExtensionValue.new(
                type, payload.dup.force_encoding(Encoding::BINARY)
              )
            end
          )
        end
        factory
      end

      def read(bytes)
        frames = FrameReader.scan(bytes)
        raise RegistryError.new("a volume must contain at least one frame") if frames.empty?

        unpacker = factory.unpacker
        values = []
        frames.each do |frame|
          unpacker.feed(frame.bytes)
          values << unpacker.read
        end
        values.length == 1 ? values.first : values
      rescue UnknownExtTypeError => error
        raise RegistryError.new("volume contains an extension type outside the formal registry: #{error.message}")
      end

      private

      def build_entries
        entries = {}
        @assignment.each do |material_id, selection|
          material = @manifest.material(material_id)
          entries[selection[:type]] = Entry.new(
            material: material_id,
            type: selection[:type],
            format: selection[:format],
            description: material.respond_to?(:description) ? material.description : nil,
            retention: false
          )
        end
        entries
      end

      def validate!
        type_owners = {}
        formal_entries.each do |entry|
          if type_owners.key?(entry.type)
            raise RegistryError.new(
              "formal type #{entry.type} is assigned to more than one material",
              type: entry.type, materials: [type_owners[entry.type], entry.material]
            )
          end
          type_owners[entry.type] = entry.material
        end

        return if formal_entries.empty?
        return if formal_entries.all? { |entry| entry.type && entry.format }

        raise RegistryError.new("every formal registration needs a target type and payload format")
      end
    end
  end
end
