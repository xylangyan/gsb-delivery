require "json"
require "digest"
require_relative "manifest"

module MessagePack
  module Archive
    class ConsolidationError < StandardError
      attr_reader :details

      def initialize(message, details = {})
        @details = details
        super(message)
      end
    end

    RetainedEntry = Struct.new(
      :volume, :frame, :offset, :path, :original_type, :original_label,
      :original_payload, :original_payload_sha256, :original_frame_sha256,
      keyword_init: true
    )

    FrameRecord = Struct.new(
      :volume, :ordinal, :original_ordinal, :offset, :length,
      :original_offset, :original_length, :original_sha256, :sha256,
      :changed, keyword_init: true
    )

    Deliverable = Struct.new(
      :volumes, :registry, :retained, :frames, :changed, :changed_frames,
      :changed_bytes, :direction, keyword_init: true
    ) do
      def report?
        false
      end
    end

    ConflictReport = Struct.new(
      :kind, :conflicts, :registry, :direction, keyword_init: true
    ) do
      def report?
        true
      end

      def to_h
        {
          "status" => "conflict",
          "kind" => kind.to_s,
          "direction" => direction,
          "conflicts" => conflicts
        }
      end
    end

    # Plans and emits canonical volumes from one signed manifest.
    #
    # All volumes are planned together. A target extension type may identify
    # only one material, and each material may use only one target payload
    # format. A retained source keeps both its original type byte and its
    # original payload bytes. Nothing is emitted unless every volume fits its
    # signed capacity and every rewritten frame fits its signed frame limit.
    class Consolidator
      DIRECTIONS = %w[preserve-canonical-order timestamp-order].freeze

      def initialize(manifest)
        @manifest = manifest
        @formats = manifest.formats
      end

      def deliver(direction = nil)
        choose(direction)
      end

      # Evaluates one concrete global assignment. `assignments` maps material
      # id to {"type" => ..., "format" => ...}. A partial assignment only
      # narrows a material's signed allowance; every value still has to appear
      # in the signed allowance.
      def evaluate(direction = nil, assignments = nil)
        direction ||= default_direction
        validate_direction!(direction)
        assignment = build_assignment(assignments)
        return assignment unless assignment.is_a?(Assignment)

        rewrites = build_rewrites(assignment.registry)
        return rewrites unless rewrites.is_a?(Hash) && rewrites[:rewrites]

        build_deliverable(direction, assignment.registry, rewrites[:rewrites])
      end

      # Chooses the deliverable with the fewest actually changed source frames.
      # Ties are broken by total changed bytes, then canonical order.
      def choose(direction = nil)
        direction ||= default_direction
        validate_direction!(direction)
        candidates = enumerate_assignments
        best_plan = nil
        failed = []

        candidates.each do |candidate|
          plan = evaluate(direction, candidate)
          if plan.is_a?(Deliverable)
            key = [plan.changed_frames, plan.changed_bytes]
            current = [best_plan.changed_frames, best_plan.changed_bytes] if best_plan
            best_plan = plan if best_plan.nil? || (key <=> current) < 0
          else
            failed << { candidate: candidate, report: plan }
          end
        end

        return best_plan if best_plan
        return ConflictReport.new(kind: :signoff, conflicts: [], registry: {}, direction: direction) if failed.empty?

        details = failed.flat_map do |failure|
          failure[:report].conflicts.map do |conflict|
            conflict.merge("assignment" => failure[:candidate])
          end
        end
        deduped = details.uniq { |conflict| Manifest.canonical_json(conflict) }
        ConflictReport.new(
          kind: :conflict,
          conflicts: deduped,
          registry: failed.first[:report].registry || {},
          direction: direction
        )
      end

      def enumerate_assignments
        formal = @manifest.materials.values.reject(&:retention)
        return [{}] if formal.empty?

        grid = formal.map do |material|
          material.allowed_types.flat_map do |type|
            material.allowed_formats.map do |format|
              choice = { "type" => type, "format" => format }
              [material.id, choice]
            end
          end
        end
        combine = lambda do |index, prefix|
          return [prefix] if index == grid.length

          grid[index].flat_map do |id, choice|
            combine.call(index + 1, prefix.merge(id => choice))
          end
        end
        combine.call(0, {})
      end

      private

      def default_direction
        @manifest.raw.fetch("direction", "preserve-canonical-order")
      end

      def validate_direction!(direction)
        return if DIRECTIONS.include?(direction)

        raise ConsolidationError.new(
          "unknown consolidation direction #{direction.inspect}",
          direction: direction, allowed: DIRECTIONS
        )
      end


      def build_assignment(requested)
        requested ||= {}
        registry = {}
        owner_by_type = {}

        @manifest.materials.each_value do |material|
          next if material.retention

          choice = requested[material.id] || {}
          requested_type = choice["type"] || choice[:type]
          requested_format = choice["format"] || choice[:format]

          if requested_type && !material.allowed_types.include?(requested_type)
            return ConflictReport.new(
              kind: :signoff,
              conflicts: [{
                "kind" => "signoff",
                "material" => material.id,
                "target_type" => requested_type,
                "allowed_types" => material.allowed_types,
                "message" => "target type is not signed for material #{material.id}"
              }],
              registry: {},
              direction: nil
            )
          end
          if requested_format && !material.allowed_formats.include?(requested_format)
            return ConflictReport.new(
              kind: :signoff,
              conflicts: [{
                "kind" => "signoff",
                "material" => material.id,
                "target_format" => requested_format,
                "allowed_formats" => material.allowed_formats,
                "message" => "target payload format is not signed for material #{material.id}"
              }],
              registry: {},
              direction: nil
            )
          end

          types = requested_type ? [requested_type] : material.allowed_types
          formats = requested_format ? [requested_format] : material.allowed_formats
          if types.empty? || formats.empty?
            return ConflictReport.new(
              kind: :signoff,
              conflicts: [{
                "kind" => "signoff",
                "material" => material.id,
                "message" => "material #{material.id} has no usable target type/format"
              }],
              registry: {}, direction: nil
            )
          end

          registry[material.id] = {
            type: types.first,
            format: formats.first,
            allowed_types: types,
            allowed_formats: formats
          }
          types.each do |candidate|
            if owner_by_type.key?(candidate) && owner_by_type[candidate] != material.id
              return ConflictReport.new(
                kind: :signoff,
                conflicts: [{
                  "kind" => "signoff",
                  "target_type" => candidate,
                  "materials" => [owner_by_type[candidate], material.id].uniq,
                  "message" => "target type #{candidate} would register more than one material"
                }],
                registry: {}, direction: nil
              )
            end
            if @manifest.reserved_types.include?(candidate)
              return ConflictReport.new(
                kind: :signoff,
                conflicts: [{
                  "kind" => "signoff",
                  "target_type" => candidate,
                  "material" => material.id,
                  "reserved_for" => @manifest.retained_type_uses.select { |_v, t| t == candidate }.map(&:first),
                  "message" => "target type #{candidate} is reserved by retained original content"
                }],
                registry: {}, direction: nil
              )
            end
            owner_by_type[candidate] = material.id
          end
        end

        Assignment.new(registry)
      end

      def build_rewrites(registry)
        rewrites = {}
        uses = Hash.new { |hash, key| hash[key] = [] }
        conflicts = []

        @manifest.volumes.each do |volume|
          volume.frames.each do |frame|
            frame.node.walk do |node, path|
              next unless node.is_a?(ExtNode)

              registration = volume.registrations[node.ext_type]
              unless registration
                conflicts << {
                  "kind" => "signoff", "volume" => volume.id,
                  "frame" => frame.ordinal, "offset" => frame.offset,
                  "path" => path, "source_type" => node.ext_type,
                  "message" => "source type has no old registration"
                }
                next
              end

              material = @manifest.material(registration.material)
              uses[material.id] << {
                "volume" => volume.id, "frame" => frame.ordinal,
                "path" => path, "source_type" => node.ext_type
              }
              entry = {
                volume: volume, frame: frame, path: path, node: node,
                registration: registration, material: material
              }

              if registration.retention?
                entry.merge!(desired_type: node.ext_type, desired_format: nil, payload: node.payload)
              else
                assignment = registry[material.id]
                unless assignment
                  conflicts << {
                    "kind" => "signoff", "material" => material.id,
                    "volume" => volume.id, "frame" => frame.ordinal,
                    "path" => path, "message" => "material has no target assignment"
                  }
                  next
                end

                value = PayloadFormat.decode(registration.format, @formats, node.payload)
                unless PayloadFormat.covers?(assignment[:format], @formats, value)
                  conflicts << {
                    "kind" => "field_range",
                    "volume" => volume.id, "frame" => frame.ordinal,
                    "offset" => frame.offset, "path" => path,
                    "source_type" => node.ext_type,
                    "source_format" => registration.format,
                    "value" => value,
                    "target_format" => assignment[:format],
                    "minimum" => @formats.fetch(assignment[:format]).min,
                    "maximum" => @formats.fetch(assignment[:format]).max,
                    "message" => "source value cannot be represented in the target payload format"
                  }
                  next
                end

                entry.merge!(
                  desired_type: assignment[:type],
                  desired_format: assignment[:format],
                  payload: PayloadFormat.encode(assignment[:format], @formats, value)
                )
              end

              rewrites[rewrite_key(volume.id, frame.ordinal, path)] = entry
            end
          end
        end

        formal_ids = @manifest.materials.values.reject(&:retention).map(&:id)
        formal_ids.each do |id|
          next if uses.key?(id)

          conflicts << {
            "kind" => "signoff", "material" => id,
            "message" => "formal material #{id} has no source registration in any signed volume"
          }
        end

        unless conflicts.empty?
          return ConflictReport.new(kind: conflicts.first["kind"].to_sym,
                                    conflicts: conflicts, registry: registry, direction: nil)
        end

        { rewrites: rewrites }
      rescue PayloadFormatError => error
        ConflictReport.new(
          kind: :payload,
          conflicts: [{ "kind" => "payload", "message" => error.message }],
          registry: registry, direction: nil
        )
      end

      def build_deliverable(direction, registry, rewrites)
        volumes = {}
        changed = []
        retained = []
        frames = []
        conflicts = []

        @manifest.volumes.each do |volume|
          original_frames = volume.frames
          ordered = order_frames(original_frames, direction)
          output = []
          volume_conflicts = []
          changed_hashes = []
          cursor = 0

          ordered.each_with_index do |original_frame, output_ordinal|
            result = rewrite_frame(volume, original_frame, rewrites)
            if result.is_a?(ConflictReport)
              volume_conflicts.concat(result.conflicts)
              next
            end
            output << result[:bytes]
            changed_hashes << result[:changed] if result[:changed]
            retained.concat(result[:retained])

            frames << FrameRecord.new(
              volume: volume.id,
              ordinal: output_ordinal,
              original_ordinal: original_frame.ordinal,
              offset: cursor,
              length: result[:bytes].bytesize,
              original_offset: original_frame.offset,
              original_length: original_frame.length,
              original_sha256: original_frame.sha256,
              sha256: Digest::SHA256.hexdigest(result[:bytes]),
              changed: !!result[:changed]
            )
            cursor += result[:bytes].bytesize

            next unless volume.max_frame_bytes && result[:bytes].bytesize > volume.max_frame_bytes

            result[:sources].each do |source|
              volume_conflicts << {
                "kind" => "max_frame",
                "volume" => volume.id,
                "frame" => original_frame.ordinal,
                "offset" => original_frame.offset,
                "path" => source[:path],
                "source_type" => source[:source_type],
                "target_type" => source[:target_type],
                "source_format" => source[:source_format],
                "target_format" => source[:target_format],
                "rewritten_frame_bytes" => result[:bytes].bytesize,
                "max_frame_bytes" => volume.max_frame_bytes
              }
            end
          end

          bytes = output.join
          if bytes.bytesize > volume.capacity_bytes
            volume_conflicts << {
              "kind" => "capacity",
              "volume" => volume.id,
              "bytes" => bytes.bytesize,
              "capacity_bytes" => volume.capacity_bytes,
              "over_by" => bytes.bytesize - volume.capacity_bytes,
              "changed_frames" => changed_hashes.map { |entry| entry[:frame] },
              "sources" => changed_hashes.flat_map do |entry|
                entry[:changes].map do |change|
                  {
                    "frame" => entry[:frame],
                    "offset" => entry[:offset],
                    "path" => change[:path],
                    "source_type" => change[:source_type],
                    "target_type" => change[:target_type],
                    "source_format" => change[:source_format],
                    "target_format" => change[:target_format]
                  }
                end
              end
            }
          end

          unless volume_conflicts.empty?
            conflicts.concat(volume_conflicts)
            next
          end

          volumes[volume.id] = bytes
          changed.concat(changed_hashes)
        end

        unless conflicts.empty?
          kinds = conflicts.map { |conflict| conflict["kind"] }.compact.uniq
          kind = kinds.length == 1 ? kinds.first.to_sym : :conflict
          return ConflictReport.new(
            kind: kind, conflicts: conflicts,
            registry: registry, direction: direction
          )
        end

        Deliverable.new(
          volumes: volumes,
          registry: registry,
          retained: retained,
          frames: frames,
          changed: changed,
          changed_frames: changed.length,
          changed_bytes: changed.sum { |entry| entry[:new_length].to_i - entry[:original_length].to_i },
          direction: direction
        )
      end

      def rewrite_frame(volume, frame, rewrites)
        changed_entries = []
        retained_entries = []
        sources = []

        builder = lambda do |node, path|
          case node
          when ArrayNode
            new_children = node.children.each_with_index.map do |child, index|
              builder.call(child, path + [index])
            end
            ArrayNode.new(node.header, new_children)
          when MapNode
            new_children = node.children.each_with_index.map do |child, index|
              builder.call(child, path + [index])
            end
            MapNode.new(node.header, new_children)
          when ExtNode
            entry = rewrites[rewrite_key(volume.id, frame.ordinal, path)]
            return node unless entry

            if entry[:registration].retention?
              retained_entries << RetainedEntry.new(
                volume: volume.id,
                frame: frame.ordinal,
                offset: frame.offset,
                path: path,
                original_type: node.ext_type,
                original_label: entry[:registration].label,
                original_payload: node.payload.dup.force_encoding(Encoding::BINARY),
                original_payload_sha256: Digest::SHA256.hexdigest(node.payload),
                original_frame_sha256: Digest::SHA256.hexdigest(frame.bytes)
              )
              return node
            end

            return node if entry[:desired_type] == node.ext_type && entry[:payload] == node.payload

            sources << {
              path: path,
              source_type: node.ext_type,
              target_type: entry[:desired_type],
              source_format: entry[:registration].format,
              target_format: entry[:desired_format]
            }
            changed_entries << {
              frame: frame.ordinal,
              path: path,
              source_type: node.ext_type,
              target_type: entry[:desired_type],
              source_format: entry[:registration].format,
              target_format: entry[:desired_format]
            }
            build_ext_node(entry[:desired_type], entry[:payload])
          else
            node
          end
        end

        rewritten = builder.call(frame.node, [])

        touched = changed_entries.select do |entry|
          frame.frozen || path_covered?(frame.frozen_paths, entry[:path])
        end

        unless touched.empty?
          return ConflictReport.new(
            kind: :frozen,
            conflicts: touched.map do |entry|
              {
                "kind" => "frozen",
                "volume" => volume.id,
                "frame" => frame.ordinal,
                "offset" => frame.offset,
                "path" => entry[:path],
                "source_type" => entry[:source_type],
                "target_type" => entry[:target_type],
                "message" => frame.frozen ?
                  "the whole frame is signed as forbidden to change" :
                  "content is signed as forbidden to change"
              }
            end,
            registry: nil, direction: nil
          )
        end

        new_bytes = rewritten.full_bytes
        return { bytes: frame.bytes, changed: nil, retained: retained_entries, sources: [] } if new_bytes == frame.bytes

        {
          bytes: new_bytes,
          changed: {
            frame: frame.ordinal,
            offset: frame.offset,
            original_length: frame.length,
            new_length: new_bytes.bytesize,
            original_sha256: frame.sha256,
            new_sha256: Digest::SHA256.hexdigest(new_bytes),
            changes: changed_entries
          },
          retained: retained_entries,
          sources: sources
        }
      end

      def build_ext_node(type, payload)
        header = ext_header(type, payload.bytesize)
        ExtNode.new(type, header, payload, :canonical)
      end

      def ext_header(type, length)
        type_byte = type < 0 ? type + 256 : type
        case length
        when 1 then [0xd4, type_byte].pack("CC")
        when 2 then [0xd5, type_byte].pack("CC")
        when 4 then [0xd6, type_byte].pack("CC")
        when 8 then [0xd7, type_byte].pack("CC")
        when 16 then [0xd8, type_byte].pack("CC")
        else
          if length < 0x100
            [0xc7, length, type_byte].pack("CCC")
          elsif length < 0x10000
            [0xc8, length, type_byte].pack("CnC")
          elsif length < 0x1_0000_0000
            [0xc9, length, type_byte].pack("CNC")
          else
            raise ConsolidationError.new("payload is too large for MessagePack extension")
          end
        end
      end

      def path_covered?(frozen_paths, path)
        frozen_paths.any? do |frozen|
          path.first(frozen.length) == frozen
        end
      end

      def order_frames(frames, direction)
        case direction
        when "preserve-canonical-order"
          frames
        when "timestamp-order"
          frames.sort_by { |frame| [timestamp_of(frame.node), frame.ordinal] }
        else
          raise ConsolidationError.new("unknown direction #{direction.inspect}", direction: direction)
        end
      end

      def timestamp_of(node)
        if node.is_a?(MapNode)
          node.children.each_slice(2) do |key, value|
            next unless key.is_a?(RawNode) && %i[string binary].include?(key.kind)
            next unless %w[timestamp ts time].include?(key.value)

            return value.value if value.is_a?(RawNode) && value.kind == :integer
          end
        end
        0
      end

      def rewrite_key(volume_id, ordinal, path)
        [volume_id, ordinal, path]
      end
    end

    Assignment = Struct.new(:registry)
  end
end
