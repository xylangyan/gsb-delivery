# frozen_string_literal: true

require_relative "json_io"
require_relative "feature_stream"
require_relative "observation_index"

module RGeo
  module GeoJSON
    # Survey-delivery support: preserves source-record identity, member and
    # vertex order, and companion mileage observations across a GeoJSON
    # volume.
    #
    # A volume is a GeoJSON FeatureCollection. Each feature carries a source
    # record identity in its "id" member and, optionally, its source and
    # reading direction in its properties. A signed manifest describes the
    # source, the companion-observation capacity, which field values may
    # travel with the volume, and which sections may be shared between
    # readings. A companion observation table holds one row per observed
    # vertex.
    #
    # Observations are matched to geometry only by the combination of source,
    # direction, source record id, member index, and vertex index. Coordinates
    # are never used as identity, so distinct observations at the same
    # coordinate remain distinct.
    #
    # A record has a stored direction: the direction in which its coordinates
    # were measured. A reading direction is the direction an observation was
    # taken. When the reading matches the stored direction, vertex index zero
    # is the record's first stored vertex. When the reading is the opposite
    # direction, vertex index zero is the record's last stored vertex; such a
    # reading shares the stored section and must be declared shareable.
    module Delivery
      FORWARD_NAMES = %w[forward forwards fwd normal].freeze
      REVERSE_NAMES = %w[reverse reversed backward backwards back rev].freeze

      # Base class for delivery errors. +record_ids+ identifies the original
      # source records that caused the failure.
      class Error < RGeo::Error::RGeoError
        attr_reader :record_ids

        def initialize(message, record_ids: [])
          super(message)
          @record_ids = Array(record_ids).compact
        end
      end

      class ManifestError < Error; end
      class CapacityExceeded < Error; end
      class PermissionDenied < Error; end
      class Mismatch < Error; end
      class InvalidObservation < Error; end

      def self.coerce_manifest(manifest)
        return nil if manifest.nil?
        return manifest if manifest.is_a?(Manifest)

        Manifest.from(manifest)
      end

      # A single geometry position, addressed by source identity and by member
      # and vertex index within that member.
      Position = Struct.new(
        :record_id, :source, :direction, :member_index, :vertex_index,
        :coordinates, :meters,
        keyword_init: true
      ) do
        # [source, direction, record id, member index, vertex index]
        def identity
          [source, direction, record_id, member_index, vertex_index]
        end

        # Record id, member index, vertex index, metres. This is the shape the
        # mileage terminal returns.
        def to_a
          [record_id, member_index, vertex_index, meters]
        end

        def to_h
          {
            "record_id" => record_id,
            "source" => source,
            "direction" => direction,
            "member_index" => member_index,
            "vertex_index" => vertex_index,
            "meters" => meters,
            "coordinates" => coordinates,
          }
        end
      end

      # One row of the signed companion observation table.
      class Observation
        RECORD_KEYS = %w[record_id record source_record_id feature_id id survey_line_id].freeze
        SOURCE_KEYS = %w[source source_id survey origin].freeze
        DIRECTION_KEYS = %w[direction orientation reading_direction].freeze
        MEMBER_KEYS = %w[member_index member member_no part_index].freeze
        VERTEX_KEYS = %w[vertex_index vertex vertex_no point_index].freeze
        METERS_KEYS = %w[meters metres mileage chainage measure m].freeze

        attr_reader :record_id, :source, :direction, :member_index,
                    :vertex_index, :meters, :fields

        def initialize(record_id:, source:, direction:, member_index:,
                       vertex_index:, meters:, fields: {})
          @record_id = record_id
          @source = source
          @direction = direction
          @member_index = Integer(member_index)
          @vertex_index = Integer(vertex_index)
          @meters = meters.nil? ? nil : Float(meters)
          @fields = fields || {}
        end

        def self.from_hash(hash, default_source: nil, default_direction: nil)
          record_id = Delivery.fetch_any(hash, RECORD_KEYS)
          raise InvalidObservation, "Observation is missing a source record id" if record_id.nil?

          source = Delivery.fetch_any(hash, SOURCE_KEYS) || default_source
          direction = Delivery.fetch_any(hash, DIRECTION_KEYS) || default_direction
          member_index = Delivery.fetch_any(hash, MEMBER_KEYS) || 0
          vertex_index = Delivery.fetch_any(hash, VERTEX_KEYS)
          meters = Delivery.fetch_any(hash, METERS_KEYS)
          raise InvalidObservation, "Observation #{record_id} is missing a vertex index" if vertex_index.nil?
          raise InvalidObservation, "Observation #{record_id} is missing a metre value" if meters.nil?

          reserved = RECORD_KEYS + SOURCE_KEYS + DIRECTION_KEYS + MEMBER_KEYS +
                     VERTEX_KEYS + METERS_KEYS
          fields = {}
          hash.each do |key, value|
            name = key.to_s
            fields[name] = value unless reserved.include?(name)
          end

          new(
            record_id: record_id,
            source: source,
            direction: Delivery.normalize_direction(direction) || :forward,
            member_index: member_index,
            vertex_index: vertex_index,
            meters: meters,
            fields: fields
          )
        end

        def identity
          [source, direction, record_id, member_index, vertex_index]
        end

        def to_h
          {
            "record_id" => record_id,
            "source" => source,
            "direction" => direction,
            "member_index" => member_index,
            "vertex_index" => vertex_index,
            "meters" => meters,
          }
        end

        def to_a
          [record_id, member_index, vertex_index, meters]
        end
      end

      def self.normalize_direction(value)
        return nil if value.nil?

        text = value.to_s.strip.downcase
        return :forward if FORWARD_NAMES.include?(text)
        return :reverse if REVERSE_NAMES.include?(text)

        text
      end

      def self.opposite_direction(value)
        case normalize_direction(value)
        when :forward then :reverse
        when :reverse then :forward
        end
      end

      def self.fetch_any(hash, keys)
        keys.each do |key|
          return hash[key] if hash.key?(key)

          sym = key.to_sym
          return hash[sym] if hash.key?(sym)
        end
        nil
      end

      def self.load_json(value)
        value = value.read if value.is_a?(IO)
        if path_string?(value)
          value = File.read(value.start_with?("file:") ? value.delete_prefix("file:") : value)
        end
        value.is_a?(String) ? JsonIO.parse(value) : value
      end

      def self.path_string?(value)
        return false unless value.is_a?(String)
        return false if value.include?("\n")
        return false if value.lstrip.start_with?("[", "{")

        File.file?(value) || (value.start_with?("file:") && File.file?(value.delete_prefix("file:")))
      end

      # The signed manifest that accompanies a volume.
      class Manifest
        attr_reader :name, :source, :direction, :capacity, :permitted_fields,
                    :shareable_sections

        def initialize(source: nil, direction: nil, capacity: nil,
                       permitted_fields: nil, shareable_sections: nil, name: nil)
          @source = source.nil? ? nil : source.to_s
          @direction = Delivery.normalize_direction(direction)
          @capacity = capacity.nil? ? nil : Integer(capacity)
          @permitted_fields = permitted_fields.nil? ? nil : Array(permitted_fields).map(&:to_s)
          @shareable_sections = Array(shareable_sections).map(&:to_s)
          @name = name
          raise ManifestError, "Manifest capacity must not be negative" if @capacity&.negative?
        end

        def self.from(input)
          value = Delivery.load_json(input)
          case value
          when Manifest
            value
          when Hash
            new(
              source: Delivery.fetch_any(value, %w[source source_id survey origin]),
              direction: Delivery.fetch_any(value, %w[direction orientation reading_direction]),
              capacity: Delivery.fetch_any(value, %w[capacity observation_capacity
                                                      companion_capacity max_observations
                                                      capacity_observations]),
              permitted_fields: Delivery.fetch_any(value, %w[permitted_fields allowed_fields
                                                             permitted_properties field_values
                                                             approved_fields allow_fields
                                                             fields]),
              shareable_sections: Delivery.fetch_any(value, %w[shareable_sections shareable_members
                                                               shareable shared_sections
                                                               sections_shareable sections]),
              name: Delivery.fetch_any(value, %w[name volume])
            )
          when nil
            nil
          else
            raise ManifestError, "Unsupported manifest: #{value.class}"
          end
        end

        def permits?(field)
          return true if @permitted_fields.nil?

          @permitted_fields.include?(field.to_s)
        end

        def permits_all?
          @permitted_fields.nil?
        end

        def shareable?(record_id)
          @shareable_sections.include?(record_id.to_s)
        end

        def to_h
          {
            "name" => @name,
            "source" => @source,
            "direction" => @direction,
            "capacity" => @capacity,
            "permitted_fields" => @permitted_fields,
            "shareable_sections" => @shareable_sections,
          }
        end
      end

      # A companion observation table. Accepts an array of hashes, a hash with
      # an observations/rows member, JSON text, a path, an IO, or a CSV table.
      # Rows are retained only when the caller passes a materialized table;
      # streaming consumers should pass the raw input to ObservationIndex.
      class ObservationTable
        attr_reader :rows, :capacity

        def initialize(rows, capacity: nil)
          @rows = rows
          @capacity = capacity.nil? ? nil : Integer(capacity)
        end

        def self.from(input, default_source: nil, default_direction: nil, capacity: nil)
          value = input
          value = value.read if value.is_a?(IO)
          value = read_path(value) if path?(value)
          value = parse_text(value) if value.is_a?(String)

          case value
          when ObservationTable
            value
          when Array
            new(value.map { |row| coerce(row, default_source, default_direction) }, capacity: capacity)
          when Hash
            rows = Delivery.fetch_any(value, %w[observations rows]) || []
            table_capacity = capacity
            table_capacity = Delivery.fetch_any(value, %w[capacity observation_capacity]) if table_capacity.nil?
            new(rows.map { |row| coerce(row, default_source, default_direction) }, capacity: table_capacity)
          when nil
            new([], capacity: capacity)
          else
            raise ManifestError, "Unsupported observation table: #{value.class}"
          end
        end

        def self.path?(value)
          value.is_a?(String) && !value.include?("\n") && !value.lstrip.start_with?("[", "{") &&
            File.file?(value)
        end

        def self.read_path(value)
          value = value.delete_prefix("file:") if value.start_with?("file:")
          File.read(value)
        end

        def self.coerce(row, default_source, default_direction)
          return row if row.is_a?(Observation)

          Observation.from_hash(row, default_source: default_source, default_direction: default_direction)
        end

        def self.parse_text(text)
          stripped = text.lstrip
          if stripped.start_with?("[") || stripped.start_with?("{")
            JsonIO.parse(text)
          else
            lines = text.each_line.map(&:strip).reject(&:empty?)
            return [] if lines.empty?

            headers = lines.shift.split(",").map(&:strip)
            lines.map do |line|
              values = line.split(",").map(&:strip)
              headers.each_with_index.each_with_object({}) do |(header, index), row|
                row[header] = values[index]
              end
            end
          end
        end

        def size
          @rows.size
        end

        def each(&block)
          @rows.each(&block)
        end

        def to_a
          @rows.dup
        end

        def capacity_limit(manifest = nil)
          @capacity || manifest&.capacity
        end
      end

      # Result of a whole-volume audit.
      class Report
        attr_reader :name, :source, :direction, :records, :members,
                    :observations, :shareable_sections, :permitted_fields,
                    :capacity, :destination

        def initialize(name: nil, source: nil, direction: nil, records: 0,
                       members: 0, observations: 0, shareable_sections: [],
                       permitted_fields: nil, capacity: nil, destination: nil,
                       rows: nil)
          @name = name
          @source = source
          @direction = direction
          @records = records
          @members = members
          @observations = observations
          @shareable_sections = shareable_sections
          @permitted_fields = permitted_fields
          @capacity = capacity
          @destination = destination
          @rows = rows
        end

        def rows
          @rows || []
        end

        def to_h
          {
            "name" => @name,
            "source" => @source,
            "direction" => @direction,
            "records" => @records,
            "members" => @members,
            "observations" => @observations,
            "shareable_sections" => @shareable_sections,
            "permitted_fields" => @permitted_fields,
            "capacity" => @capacity,
            "destination" => @destination,
          }
        end
      end

      # Walks a GeoJSON FeatureCollection one feature at a time, keeping the
      # raw feature Hash so that member/vertex order, coordinates, ids, and
      # properties survive exactly.
      class Volume
        def initialize(coder = nil)
          @coder = coder
        end

        # Yields raw features in source order. Returns an Enumerator when no
        # block is given.
        def each_feature(input)
          return enum_for(:each_feature, input) unless block_given?

          FeatureStream.new(input).each_feature do |raw|
            next unless raw.is_a?(Hash) && raw["type"] == "Feature"

            record_id = raw["id"]
            raise Mismatch.new("Feature is missing a source record id", record_ids: []) if record_id.nil?

            yield raw
          end
          self
        end

        # Yields raw feature, source, stored direction, and member/vertex
        # coordinate structure for each record.
        def each_record(input, manifest = nil)
          return enum_for(:each_record, input, manifest) unless block_given?

          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          each_feature(input) do |raw|
            record_id = raw["id"]
            verify_source(raw, manifest, record_id)
            source = record_source(raw, manifest)
            stored = record_direction(raw, manifest)
            yield raw, record_id, source, stored, members_of(raw)
          end
          self
        end

        # [[vertex coordinates], ...] in stored order. Each member is one
        # component of a multi-geometry or ring; each inner array holds that
        # member's vertices in stored order.
        def members_of(raw)
          geometry = raw["geometry"]
          return [] unless geometry.is_a?(Hash)

          case geometry["type"]
          when "Point" then [[geometry["coordinates"]]]
          when "LineString" then [geometry["coordinates"]]
          when "Polygon"
            (geometry["coordinates"] || []).map { |ring| ring }
          when "MultiPoint"
            (geometry["coordinates"] || []).map { |point| [point] }
          when "MultiLineString" then geometry["coordinates"] || []
          when "MultiPolygon"
            (geometry["coordinates"] || []).flat_map { |polygon| polygon }
          when "GeometryCollection"
            (geometry["geometries"] || []).flat_map { |member| members_of("geometry" => member) }
          else
            []
          end
        end

        # Yields [member_index, vertex_index, coordinates] for a stored
        # geometry, reindexed for +reading+ relative to +stored+.
        def each_position_in(members, stored, reading)
          return enum_for(:each_position_in, members, stored, reading) unless block_given?

          flip = flip_reading?(stored, reading)
          members.each_with_index do |vertices, member_index|
            vertices = Array(vertices)
            vertices = vertices.reverse if flip
            vertices.each_with_index do |coordinates, vertex_index|
              yield member_index, vertex_index, coordinates
            end
          end
        end

        def flip_reading?(stored, reading)
          return false if reading.nil? || stored.nil?

          Delivery.opposite_direction(stored) == Delivery.normalize_direction(reading)
        end

        def record_source(raw, manifest)
          return manifest.source unless manifest.nil? || manifest.source.nil?

          properties = raw["properties"] || {}
          properties["source"] || properties["source_id"]
        end

        def record_direction(raw, manifest)
          properties = raw["properties"] || {}
          declared = Delivery.normalize_direction(properties["direction"] || properties["orientation"])
          return declared unless declared.nil?

          :forward
        end

        private

        def verify_source(raw, manifest, record_id)
          return if manifest.nil? || manifest.source.nil?

          properties = raw["properties"] || {}
          declared = properties["source"] || properties["source_id"]
          return if declared.nil? || declared.to_s == manifest.source

          raise Mismatch.new(
            "Source record #{record_id} is from source #{declared.inspect}, " \
            "not the signed source #{manifest.source.inspect}",
            record_ids: [record_id]
          )
        end
      end

      # The elevation terminal view. Reads GeoJSON and returns member
      # coordinates addressed by source record identity and indices. It never
      # uses coordinates as identity and never merges collinear records.
      class ElevationTerminal < Volume
        # Yields a Position for each vertex. +direction+ selects the reading
        # direction; when omitted, each record is read in its stored direction.
        def each_position(input, manifest: nil, direction: nil, readings: nil)
          return enum_for(:each_position, input, manifest: manifest, direction: direction, readings: readings) unless block_given?

          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          each_record(input, manifest) do |_raw, record_id, source, stored, members|
            selected = readings || [direction].compact
            selected = [stored] if selected.empty?
            selected.uniq.each do |reading|
              check_shareable(record_id, stored, reading, manifest)
              each_position_in(members, stored, reading) do |member_index, vertex_index, coordinates|
                yield Position.new(
                  record_id: record_id,
                  source: source,
                  direction: Delivery.normalize_direction(reading),
                  member_index: member_index,
                  vertex_index: vertex_index,
                  coordinates: coordinates,
                  meters: nil
                )
              end
            end
          end
          self
        end

        def positions(input, manifest: nil, direction: nil, readings: nil)
          each_position(input, manifest: manifest, direction: direction, readings: readings).to_a
        end

        # Yields one entry per geometry member with its ordered vertex
        # coordinates. This is the shape the elevation terminal returns.
        def members(input, manifest: nil, direction: nil)
          return enum_for(:members, input, manifest: manifest, direction: direction) unless block_given?

          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          each_record(input, manifest) do |_raw, record_id, source, stored, members|
            reading = direction.nil? ? stored : Delivery.normalize_direction(direction)
            check_shareable(record_id, stored, reading, manifest)
            members.each_with_index do |vertices, member_index|
              vertices = Array(vertices)
              vertices = vertices.reverse if flip_reading?(stored, reading)
              yield(
                "record_id" => record_id,
                "source" => source,
                "direction" => reading,
                "member_index" => member_index,
                "coordinates" => vertices
              )
            end
          end
          self
        end

        def member_coordinates(input, manifest: nil, direction: nil)
          members(input, manifest: manifest, direction: direction).map { |entry| entry["coordinates"] }
        end

        private

        def check_shareable(record_id, stored, reading, manifest)
          return if manifest.nil? || !flip_reading?(stored, reading)
          return if manifest.shareable?(record_id)

          raise PermissionDenied.new(
            "Source record #{record_id} cannot be shared for an opposite reading; " \
            "the signed manifest does not list it as shareable",
            record_ids: [record_id]
          )
        end
      end

      # The mileage terminal view: observations that match the signed source
      # and direction. Returns record id, member index, vertex index, metres.
      class MileageTerminal
        def initialize(manifest = nil)
          @manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
        end

        def positions(table)
          accepted(table).map do |observation|
            Position.new(
              record_id: observation.record_id,
              source: observation.source,
              direction: observation.direction,
              member_index: observation.member_index,
              vertex_index: observation.vertex_index,
              coordinates: nil,
              meters: observation.meters
            )
          end
        end

        # [record id, member index, vertex index, metres]
        def rows(table)
          accepted(table).map(&:to_a)
        end

        # Streams [record id, member index, vertex index, metres] without
        # retaining the whole table.
        def each_row(table)
          return enum_for(:each_row, table) unless block_given?

          manifest = @manifest
          capacity = table_capacity(table, manifest)
          seen = {}
          overflow_ids = []
          count = 0
          JsonArrayStream.new(table).each_element do |row|
            observation = row.is_a?(Observation) ? row : Observation.from_hash(
              row,
              default_source: manifest&.source,
              default_direction: manifest&.direction
            )
            next unless source_matches?(observation, manifest)

            verify_direction(observation)
            if seen.key?(observation.identity)
              raise Mismatch.new(
                "Duplicate observation for source record #{observation.record_id} " \
                "(source #{observation.source.inspect}, direction #{observation.direction}, " \
                "member #{observation.member_index}, vertex #{observation.vertex_index})",
                record_ids: [observation.record_id]
              )
            end
            seen[observation.identity] = true
            count += 1
            if capacity && count > capacity
              overflow_ids << observation.record_id
            end
            yield observation.to_a
          end
          return if overflow_ids.empty?

          raise CapacityExceeded.new(
            "Companion observation table holds #{count} observations " \
            "but the manifest permits #{capacity}",
            record_ids: overflow_ids
          )
        end

        def accepted(table)
          manifest = @manifest
          capacity = table_capacity(table, manifest)
          seen = {}
          accepted = []
          overflow_ids = []
          JsonArrayStream.new(table).each_element do |row|
            observation = row.is_a?(Observation) ? row : Observation.from_hash(
              row,
              default_source: manifest&.source,
              default_direction: manifest&.direction
            )
            next unless source_matches?(observation, manifest)

            verify_direction(observation)
            if seen.key?(observation.identity)
              raise Mismatch.new(
                "Duplicate observation for source record #{observation.record_id} " \
                "(source #{observation.source.inspect}, direction #{observation.direction}, " \
                "member #{observation.member_index}, vertex #{observation.vertex_index})",
                record_ids: [observation.record_id]
              )
            end
            seen[observation.identity] = true
            if capacity && accepted.size >= capacity
              overflow_ids << observation.record_id
            else
              accepted << observation
            end
          end
          unless overflow_ids.empty?
            raise CapacityExceeded.new(
              "Companion observation table holds #{accepted.size + overflow_ids.size} " \
              "observations but the manifest permits #{capacity}",
              record_ids: overflow_ids
            )
          end
          accepted
        end

        private

        def table_capacity(table, manifest)
          if table.is_a?(ObservationTable)
            return table.capacity || manifest&.capacity
          end
          if table.is_a?(Hash)
            explicit = Delivery.fetch_any(table, %w[capacity observation_capacity])
            return explicit unless explicit.nil?
          end

          manifest&.capacity
        end

        # Observations from a source other than the signed source are not the
        # same observation and are excluded rather than merged.
        def source_matches?(observation, manifest)
          return true if manifest.nil? || manifest.source.nil?
          return true if observation.source.nil?

          observation.source.to_s == manifest.source
        end

        def verify_direction(observation)
          return if %i[forward reverse].include?(observation.direction)

          raise InvalidObservation, "Observation #{observation.record_id} has an " \
                                    "unrecognised reading direction #{observation.direction.inspect}"
        end
      end

      # Audits a volume and optionally publishes it atomically. A failed audit
      # leaves any previous volume at the destination untouched.
      class Publisher < Volume
        def initialize(coder = nil)
          super
        end

        # Audit only; streams the volume and returns a Report.
        def verify(input, observations: nil, table: nil, manifest: nil, collect: true)
          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          observations ||= table
          result = cross_check(input, observations, manifest, collect: collect)
          build_report(manifest, observations, result)
        end

        # Audit and publish. +path+ (or +destination+) is only replaced after
        # every check passes.
        def publish(input, observations: nil, table: nil, manifest: nil,
                    path: nil, destination: nil, collect: false)
          path ||= destination
          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          observations ||= table
          return verify(input, table: observations, manifest: manifest, collect: collect) if path.nil?

          result = publish_stream(input, observations, manifest, path, collect: collect)
          build_report(manifest, observations, result, destination: path)
        end

        # Audit only, reading the volume from a path.
        def verify_file(path, observations: nil, table: nil, manifest: nil, collect: true)
          File.open(path, "rb") do |io|
            verify(io, observations: observations, table: table, manifest: manifest,
                   collect: collect)
          end
        end

        # Audit and publish, reading the volume from a path.
        def publish_file(path, observations: nil, table: nil, manifest: nil, destination: nil)
          File.open(path, "rb") do |io|
            publish(io, observations: observations, table: table, manifest: manifest,
                    destination: destination)
          end
        end

        # The signed manifest summary: shareable sections, permitted field
        # values, and companion-observation capacity.
        def signoff(manifest, observations: nil, table: nil)
          manifest = Manifest.from(manifest) unless manifest.nil? || manifest.is_a?(Manifest)
          observations ||= table
          {
            "shareable_sections" => manifest ? manifest.shareable_sections : [],
            "permitted_fields" => manifest ? manifest.permitted_fields : nil,
            "capacity" => capacity_for(manifest, observations),
          }
        end

        private

        # Streams the volume once. Counts every record and member, matches
        # each accepted observation against exactly one member/vertex, and
        # rejects a volume that lacks permission to carry a field value or to
        # share a section.
        def cross_check(input, table, manifest, collect: false)
          terminal = ElevationTerminal.new(@coder)
          index = ObservationIndex.from(table, manifest)
          records = 0
          members = 0
          rows = collect ? [] : nil
          denied_fields = []
          denied_records = []

          terminal.each_record(input, manifest) do |raw, record_id, source, stored, member_list|
            check_fields(raw, manifest, denied_fields, denied_records)
            records += 1
            members += member_list.size

            readings = index.directions_for(source, record_id)
            next if readings.nil?

            readings.each do |reading|
              unless reading == stored || reading == Delivery.opposite_direction(stored)
                raise Mismatch.new(
                  "Observation for source record #{record_id} is read #{reading}, " \
                  "but the record is stored #{stored}",
                  record_ids: [record_id]
                )
              end
              if reading != stored && !manifest.nil? && !manifest.shareable?(record_id)
                raise PermissionDenied.new(
                  "Source record #{record_id} cannot be shared for an opposite reading; " \
                  "the signed manifest does not list it as shareable",
                  record_ids: [record_id]
                )
              end

              terminal.each_position_in(member_list, stored, reading) do |member_index, vertex_index, coordinates|
                meters = index.take(source, reading, record_id, member_index, vertex_index)
                next if meters.nil?

                rows << row_for(record_id, source, reading, member_index, vertex_index, coordinates, meters) if collect
              end
            end
          end

          raise_permission_denied(denied_fields, denied_records)
          index.finish_unresolved!

          {
            records: records,
            members: members,
            observations: index.size,
            matched: index.matched,
            rows: rows || [],
          }
        end

        def publish_stream(input, table, manifest, path, collect:)
          index = ObservationIndex.from(table, manifest)
          tmp = "#{path}.tmp-#{Process.pid}"
          records = 0
          members = 0
          rows = collect ? [] : nil
          denied_fields = []
          denied_records = []
          terminal = ElevationTerminal.new(@coder)

          begin
            File.open(tmp, "wb") do |io|
              io.write(volume_prefix(manifest))
              first = true

              terminal.each_record(input, manifest) do |raw, record_id, source, stored, member_list|
                check_fields(raw, manifest, denied_fields, denied_records)
                records += 1
                members += member_list.size

                readings = index.directions_for(source, record_id)
                unless readings.nil?
                  readings.each do |reading|
                    unless reading == stored || reading == Delivery.opposite_direction(stored)
                      raise Mismatch.new(
                        "Observation for source record #{record_id} is read #{reading}, " \
                        "but the record is stored #{stored}",
                        record_ids: [record_id]
                      )
                    end
                    if reading != stored && !manifest.nil? && !manifest.shareable?(record_id)
                      raise PermissionDenied.new(
                        "Source record #{record_id} cannot be shared for an opposite reading; " \
                        "the signed manifest does not list it as shareable",
                        record_ids: [record_id]
                      )
                    end

                    terminal.each_position_in(member_list, stored, reading) do |member_index, vertex_index, coordinates|
                      meters = index.take(source, reading, record_id, member_index, vertex_index)
                      next if meters.nil?

                      if collect
                        rows << row_for(record_id, source, reading, member_index, vertex_index,
                                        coordinates, meters)
                      end
                    end
                  end
                end

                io.write(",") unless first
                io.write(JsonIO.generate(raw))
                first = false
              end
              io.write("]}")
            end

            raise_permission_denied(denied_fields, denied_records)
            index.finish_unresolved!
            File.rename(tmp, path)
          rescue StandardError
            File.delete(tmp) if File.exist?(tmp)
            raise
          end

          {
            records: records,
            members: members,
            observations: index.size,
            matched: index.matched,
            rows: rows || [],
          }
        end

        def raise_permission_denied(denied_fields, denied_records)
          return if denied_fields.empty?

          raise PermissionDenied.new(
            "Field values are not permitted to travel with this volume: " \
            "#{denied_fields.uniq.sort.join(', ')}",
            record_ids: denied_records
          )
        end

        def row_for(record_id, source, direction, member_index, vertex_index, coordinates, meters)
          {
            "record_id" => record_id,
            "source" => source,
            "direction" => direction,
            "member_index" => member_index,
            "vertex_index" => vertex_index,
            "meters" => meters,
            "coordinates" => coordinates,
          }
        end

        def volume_prefix(manifest)
          prefix = +"{\"type\":\"FeatureCollection\""
          prefix << ",\"name\":#{JsonIO.generate(manifest.name)}" if manifest&.name
          prefix << ",\"features\":["
          prefix
        end

        def check_fields(raw, manifest, denied_fields, denied_records)
          return if manifest.nil? || manifest.permits_all?

          (raw["properties"] || {}).each_key do |key|
            next if manifest.permits?(key)

            denied_fields << key.to_s
            denied_records << raw["id"]
          end
        end

        def build_report(manifest, table, result, destination: nil)
          Report.new(
            name: manifest&.name,
            source: manifest&.source,
            direction: manifest&.direction,
            records: result[:records],
            members: result[:members],
            observations: result[:observations],
            shareable_sections: manifest ? manifest.shareable_sections : [],
            permitted_fields: manifest ? manifest.permitted_fields : nil,
            capacity: capacity_for(manifest, table),
            destination: destination,
            rows: result[:rows]
          )
        end

        def capacity_for(manifest, table)
          return manifest.capacity if manifest&.capacity
          return table.capacity if table.is_a?(ObservationTable)

          nil
        end
      end

      class << self
        def verify(input, observations: nil, table: nil, manifest: nil)
          Publisher.new.verify(input, observations: observations, table: table, manifest: manifest)
        end

        def publish(input, observations: nil, table: nil, manifest: nil, path: nil, destination: nil)
          Publisher.new.publish(input, observations: observations, table: table,
                                manifest: manifest, path: path, destination: destination)
        end

        def signoff(manifest, observations: nil, table: nil)
          Publisher.new.signoff(manifest, observations: observations, table: table)
        end

        def observations(input, manifest: nil, default_source: nil, default_direction: nil)
          ObservationTable.from(input, default_source: default_source || manifest&.source,
                                default_direction: default_direction || manifest&.direction)
        end

        def each_row(input, manifest: nil)
          MileageTerminal.new(manifest).each_row(input)
        end

        def each_position(input, manifest: nil, direction: nil)
          ElevationTerminal.new.each_position(input, manifest: manifest, direction: direction)
        end
      end
    end

    # Convenience aliases for the delivery vocabulary.
    Survey = Delivery
    Observation = Delivery::Observation
    Manifest = Delivery::Manifest
    DeliveryError = Delivery::Error
  end
end
