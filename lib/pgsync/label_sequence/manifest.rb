require "yaml"

module PgSync
  module LabelSequence
    # Loads and validates a handoff sheet.
    #
    # write_stopped:       application writes are confirmed stopped
    # no_cached_sessions:  no old session can still hold cached sequence values
    # sequences:           ordered list; each entry is one physical sequence,
    #                      even when several tables draw numbers from it
    class Manifest
      attr_reader :path, :label_domain, :entries

      def self.load(path)
        raise Error, "Handoff file not found: #{path}" unless File.exist?(path)
        raw =
          begin
            YAML.safe_load(File.read(path), permitted_classes: [Symbol]) || {}
          rescue Psych::SyntaxError => e
            raise Error, "Invalid handoff file: #{e.message}"
          end
        new(raw, path)
      end

      def initialize(raw, path = nil)
        @path = path
        @raw = raw
        @label_domain = raw["label_domain"] || "default"
        validate_flags!
        @entries = build_entries
      end

      def order
        entries.map(&:key)
      end

      private

      def validate_flags!
        unless @raw["write_stopped"] == true
          raise Error, "Handoff rejected: the application must be write-stopped (write_stopped: true)"
        end
        unless @raw["no_cached_sessions"] == true
          raise Error, "Handoff rejected: confirm no old session holds cached numbers (no_cached_sessions: true)"
        end
      end

      def build_entries
        raw_entries = @raw["sequences"]
        raise Error, "Handoff file lists no sequences" unless raw_entries.is_a?(Array) && raw_entries.any?

        keys = Set.new
        raw_entries.map do |entry|
          raise Error, "Handoff entry is missing a sequence name: #{entry.inspect}" unless entry["sequence"].is_a?(String)
          sequence = parse_sequence(entry["sequence"])
          unless keys.add?(sequence_key(sequence))
            raise Error, "Sequence #{entry["sequence"]} appears more than once; merge shared tables into one entry"
          end
          guarantee = fetch_guarantee(entry)
          Entry.new(
            sequence: sequence,
            guarantee: guarantee,
            claims: fetch_claims(guarantee, entry),
            occupancy_sources: fetch_sources(entry["occupancy"]),
            reserved_ranges: fetch_ranges(entry["reserved"])
          )
        end
      end

      def fetch_guarantee(entry)
        guarantee = entry["guarantee"]
        unless guarantee.is_a?(Integer) && guarantee > 0
          raise Error, "Sequence #{entry["sequence"]}: guarantee must be a positive integer"
        end
        guarantee
      end

      def fetch_claims(guarantee, entry)
        claims = entry["claims"] || []
        unless claims.is_a?(Array) && claims.all? { |c| c.is_a?(Hash) && c["table"].is_a?(String) && c["count"].is_a?(Integer) && c["count"] > 0 }
          raise Error, "Sequence #{entry["sequence"]}: claims must be tables with positive integer counts"
        end
        total = claims.sum { |c| c["count"] }
        if total != guarantee
          raise Error, "Sequence #{entry["sequence"]}: claim counts (#{total}) must equal guarantee (#{guarantee})"
        end
        claims.map { |c| Claim.new(table: c["table"], count: c["count"]) }
      end

      def fetch_sources(sources)
        return [] if sources.nil?
        unless sources.is_a?(Array) && sources.all? { |s| s.is_a?(Hash) && s["table"].is_a?(String) && s["column"].is_a?(String) }
          raise Error, "occupancy entries need table and column names"
        end
        sources.map { |s| OccupancySource.new(table: s["table"], column: s["column"]) }
      end

      def fetch_ranges(ranges)
        return [] if ranges.nil?
        unless ranges.is_a?(Array) && ranges.all? { |r| r.is_a?(Array) && r.size == 2 && r.all? { |v| v.is_a?(Integer) } }
          raise Error, "reserved ranges must be [lo, hi] integer pairs"
        end
        ranges.map { |lo, hi| NumberRange.new(lo, hi) }
      end

      def parse_sequence(value)
        schema, name = value.split(".", 2)
        raise Error, "Fully qualify sequences with schema: #{value}" unless schema && name
        Sequence.new(schema, name, column: nil)
      end

      def sequence_key(sequence)
        [sequence.schema, sequence.name]
      end
    end

    class Entry
      attr_reader :sequence, :guarantee, :claims, :occupancy_sources, :reserved_ranges

      def initialize(sequence:, guarantee:, claims:, occupancy_sources:, reserved_ranges:)
        @sequence = sequence
        @guarantee = guarantee
        @claims = claims
        @occupancy_sources = occupancy_sources
        @reserved_ranges = reserved_ranges
      end

      def key
        sequence.full_name
      end
    end

    class Claim
      attr_reader :table, :count

      def initialize(table:, count:)
        @table = table
        @count = count
      end
    end

    class OccupancySource
      attr_reader :table, :column

      def initialize(table:, column:)
        @table = table
        @column = column
      end
    end
  end
end
