require "json"
require "digest"
require "optparse"
require_relative "manifest"
require_relative "consolidator"
require_relative "registry"
require_relative "publisher"

module MessagePack
  module Archive
    # Command-line entry point:
    #
    #   ruby -Ilib -rmsgpack/archive/cli -e "MessagePack::Archive::CLI.run(ARGV)" \
    #     plan   signed-manifest.json [--direction ...] [--out release]
    #   ruby ... sign signed-manifest.json [--write path]
    #   ruby ... read release-directory signed-manifest.json
    #
    # `--index N:OFFSET:LENGTH` may be repeated to build a manifest's frames
    # from a real volume before signing.
    module CLI
      module_function

      def run(argv)
        command = argv.shift
        case command
        when "sign"
          sign(argv)
        when "plan"
          plan(argv)
        when "read"
          read(argv)
        when "inspect"
          inspect_volume(argv)
        else
          warn <<~USAGE
            usage:
              msgpack-archive sign MANIFEST [--write PATH]
              msgpack-archive plan MANIFEST [--direction ORDER] [--out DIR] [--assignment MATERIAL:TYPE:FORMAT]...
              msgpack-archive read RELEASE-DIR MANIFEST
              msgpack-archive inspect VOLUME [--offset N] [--length N]
          USAGE
          2
        end
      end

      def sign(argv)
        path = argv.shift or usage_error("missing manifest path")
        write_path = path
        OptionParser.new do |options|
          options.on("--write PATH") { |value| write_path = value }
        end.parse!(argv)

        raw = JSON.parse(File.binread(path))
        raw["signoff"] = {
          "algorithm" => "sha256",
          "scope" => "manifest-without-signoff",
          "sha256" => Manifest.sign(raw)
        }
        File.binwrite(write_path, JSON.pretty_generate(raw) + "\n")
        puts "#{write_path}: #{raw['signoff']['sha256']}"
        0
      rescue Errno::ENOENT, JSON::ParserError => error
        warn error.message
        1
      end

      def plan(argv)
        path = argv.shift or usage_error("missing manifest path")
        direction = nil
        out = nil
        assignments = {}
        OptionParser.new do |options|
          options.on("--direction ORDER") { |value| direction = value }
          options.on("--out DIR") { |value| out = value }
          options.on("--assignment MATERIAL:TYPE:FORMAT") do |value|
            material, type, format = value.split(":", 3)
            usage_error("bad assignment #{value.inspect}") unless material && type && format
            assignments[material] = {
              "type" => Integer(type),
              "format" => format
            }
          end
        end.parse!(argv)

        manifest = Manifest.load(path)
        consolidator = Consolidator.new(manifest)
        direction ||= manifest.raw.fetch("direction", "preserve-canonical-order")
        result = if assignments.empty?
                   consolidator.choose(direction)
                 else
                   consolidator.evaluate(direction, assignments)
                 end

        if result.is_a?(Deliverable)
          if out
            publisher = Publisher.new(manifest, result)
            release = publisher.publish(out)
            puts JSON.pretty_generate(
              "status" => "delivered",
              "release" => release,
              "changed_frames" => result.changed_frames,
              "changed_bytes" => result.changed_bytes,
              "volumes" => result.volumes.transform_values { |bytes| bytes.bytesize }
            )
          else
            puts JSON.pretty_generate(
              "status" => "deliverable",
              "changed_frames" => result.changed_frames,
              "changed_bytes" => result.changed_bytes,
              "registry" => result.registry.transform_values do |entry|
                { "type" => entry[:type], "format" => entry[:format] }
              end,
              "volumes" => result.volumes.transform_values { |bytes| bytes.bytesize },
              "retained" => result.retained.map(&:to_h)
            )
          end
          0
        else
          if out
            path = Publisher.write_conflict(out, manifest, result)
            warn "conflict report written to #{path}"
          end
          puts JSON.pretty_generate(
            "status" => "conflict",
            "kind" => result.kind,
            "direction" => result.direction,
            "conflicts" => result.conflicts
          )
          1
        end
      rescue ManifestError, ConsolidationError, RegistryError => error
        warn error.message
        warn JSON.pretty_generate(error.details) if error.respond_to?(:details) && error.details
        1
      end

      def read(argv)
        directory = argv.shift or usage_error("missing release directory")
        path = argv.shift or usage_error("missing manifest path")
        manifest = Manifest.load(path)
        reader = ReleaseReader.new(directory, manifest)
        frames = reader.read_volumes
        puts JSON.pretty_generate(
          "status" => "reopened",
          "frames" => frames.map do |frame|
            {
              "volume" => frame.volume,
              "ordinal" => frame.ordinal,
              "offset" => frame.offset,
              "length" => frame.length,
              "value" => frame.value
            }
          end
        )
        0
      end

      def inspect_volume(argv)
        path = argv.shift or usage_error("missing volume path")
        offset = 0
        length = nil
        OptionParser.new do |options|
          options.on("--offset N", Integer) { |value| offset = value }
          options.on("--length N", Integer) { |value| length = value }
        end.parse!(argv)

        bytes = File.binread(path)
        if length
          node, consumed = FrameReader.parse_value(bytes, offset)
          frames = [Frame.new(ordinal: 0, offset: offset, length: consumed - offset,
                              bytes: bytes.byteslice(offset, consumed - offset), node: node)]
        else
          frames = FrameReader.scan(bytes)
        end
        inspected = frames.map do |frame|
            {
              "ordinal" => frame.ordinal,
              "offset" => frame.offset,
              "length" => frame.length,
              "sha256" => Digest::SHA256.hexdigest(frame.bytes),
              "exts" => ext_entries(frame.node)
            }
          end
        puts JSON.pretty_generate(
          "bytes" => bytes.bytesize,
          "sha256" => Digest::SHA256.hexdigest(bytes),
          "frames" => inspected
        )
        0
      end

      def ext_entries(node)
        entries = []
        node.walk do |child, path|
          next unless child.is_a?(ExtNode)

          entries << {
            "path" => path,
            "type" => child.ext_type,
            "format" => child.family.to_s,
            "payload_bytes" => child.payload.bytesize
          }
        end
        entries
      end

      def usage_error(message)
        warn message
        exit 2
      end
    end
  end
end
