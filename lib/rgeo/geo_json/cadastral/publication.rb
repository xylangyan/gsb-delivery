# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # An immutable original publication. All records are active, and each one
      # keeps the exact original feature/geometry payload it was read from.
      class Publication
        EDITION_KEYS = %w[edition edition_id period publication_edition 期 刊期].freeze
        PARCEL_KEYS = %w[parcel_id parcel parcel_no parcel_number 宗地号 宗地].freeze
        AREA_KEYS = %w[area_id area_no area_number region_id region_no 区域号 区域].freeze
        MEMBER_LIST_KEYS = %w[members member_areas areas regions parts 成员 区域列表 区域明细].freeze
        MEMBER_INDEX_KEYS = %w[member_index member_no member 成员序号 成员索引].freeze
        MEMBER_POSITION_KEYS = %w[member_position position 成员位置 位置].freeze

        attr_reader :edition, :records, :raw, :parcels

        def initialize(edition:, records:, raw: nil)
          @edition = Util.normalize_edition(edition)
          @records = records.freeze
          @raw = raw
          @parcels = @records.group_by(&:parcel_id)
        end

        def self.load(input, edition: nil, geo_factory: nil, coder: nil)
          reader = PublicationReader.new(input, edition: edition, geo_factory: geo_factory, coder: coder)
          reader.publication
        end

        def record_for(ref, strict: true)
          candidates = records.select do |record|
            if strict
              ref.matches_record?(record)
            else
              ref.matches_locators?(record)
            end
          end
          candidates.size == 1 ? candidates.first : nil
        end

        def records_for(ref, strict: true)
          records.select do |record|
            strict ? ref.matches_record?(record) : ref.matches_locators?(record)
          end
        end

        def record_by_id(record_id)
          records.find { |record| record.id.to_s == record_id.to_s }
        end

        def records_for_parcel(parcel_id)
          records.select { |record| record.parcel_id == parcel_id.to_s }
        end

        def raw_for_parcel(parcel_id)
          return nil unless raw.is_a?(Hash)

          features = raw["features"]
          return nil unless features.is_a?(Array)

          features.select { |feature| feature_parcel_id(feature) == parcel_id.to_s }
        end

        def raw_feature_for(record)
          record.raw_feature
        end

        def raw_geometry_for(record)
          record.raw_geometry
        end

        def original_geojson
          Util.deep_dup(raw)
        end

        def raw_for_area(parcel_id, area_id)
          features = raw.is_a?(Hash) ? raw["features"] : nil
          return nil unless features.is_a?(Array)

          features.select do |feature|
            next false unless feature.is_a?(Hash)

            properties = Util.deep_stringify(feature["properties"] || {})
            Util.fetch_any(properties, Publication::PARCEL_KEYS).to_s == parcel_id.to_s &&
              Util.fetch_any(properties, Publication::AREA_KEYS).to_s == area_id.to_s
          end
        end

        private

        def feature_parcel_id(feature)
          properties = feature.is_a?(Hash) ? feature["properties"] : nil
          Util.fetch_any(properties, PARCEL_KEYS)&.to_s
        end
      end

      # Parses publication GeoJSON without changing the behavior of the ordinary
      # RGeo::GeoJSON coder.
      class PublicationReader
        def initialize(input, edition: nil, geo_factory: nil, coder: nil)
          @coder = coder || Coder.new(geo_factory: geo_factory || RGeo::Cartesian.preferred_factory)
          @explicit_edition = edition
          @source_raw = preserve_raw(input)
          @raw = normalize_raw(input)
        end

        def publication
          root = @raw
          feature_hashes = extract_features(root)
          records = []
          counters = Hash.new(0)

          feature_hashes.each do |feature|
            properties = Util.deep_stringify(feature["properties"] || {})
            edition = Util.fetch_any(properties, Publication::EDITION_KEYS, @explicit_edition)
            parcel_id = Util.fetch_any(properties, Publication::PARCEL_KEYS)
            area_id = Util.fetch_any(properties, Publication::AREA_KEYS)
            member_index = explicit_member_index(properties)
            geometry_json = feature["geometry"]

            if geometry_json && geometry_json["type"] == "GeometryCollection"
              parse_collection(feature, properties, edition, parcel_id, geometry_json, records, counters)
            else
              parse_area(feature, properties, edition, parcel_id, area_id, member_index, geometry_json, records, counters)
            end
          end

          Publication.new(edition: @explicit_edition || dominant_edition(records), records: records, raw: document_raw)
        end

        private

        def preserve_raw(input)
          value = input.is_a?(IO) ? input.read : input
          value = Coder.new.encode(value) if Util.geojson_object?(value)
          Util.deep_dup(value)
        end

        def normalize_raw(input)
          value = input.is_a?(IO) ? input.read : input
          value = Coder.new.encode(value) if Util.geojson_object?(value)
          value = MultiJson.load(value) if value.is_a?(String)
          Util.deep_stringify(value)
        rescue MultiJson::ParseError
          nil
        end

        def document_raw
          @source_raw
        end

        def extract_features(root)
          case root
          when Hash
            if root["type"] == "FeatureCollection"
              Array(root["features"]).select { |feature| feature.is_a?(Hash) && feature["type"] == "Feature" }
            elsif root["type"] == "Feature"
              [root]
            else
              []
            end
          when Array
            root.select { |feature| feature.is_a?(Hash) && feature["type"] == "Feature" }
          else
            []
          end
        end

        def explicit_member_index(properties)
          index = Util.fetch_any(properties, Publication::MEMBER_INDEX_KEYS)
          return index.to_i unless index.nil?

          position = Util.fetch_any(properties, Publication::MEMBER_POSITION_KEYS)
          position.nil? ? nil : position.to_i - 1
        end

        def parse_collection(feature, properties, edition, parcel_id, geometry_json, records, counters)
          members = Array(geometry_json["geometries"])
          member_specs = member_specs_for(properties)
          members.each_with_index do |member_json, index|
            spec = member_specs[index]
            member_properties = Util.deep_stringify(member_json["properties"] || {})
            member_properties = Util.deep_stringify(spec).merge(member_properties) if spec.is_a?(Hash)
            member_area_id = Util.fetch_any(member_properties, Publication::AREA_KEYS)
            member_area_id ||= member_area_id_from_legacy(member_json)
            member_area_id ||= spec.to_s if spec.is_a?(String) || spec.is_a?(Symbol)
            member_area_id = default_area_id(parcel_id, index) if member_area_id.nil?
            member_index = Util.fetch_any(member_properties, Publication::MEMBER_INDEX_KEYS)
            member_index = index if member_index.nil?
            geometry = decode(member_json)
            declared = Util.fetch_any(member_properties, %w[area declared_area 面积])
            declared ||= spec if spec.is_a?(Numeric)
            records << build_record(
              edition: edition,
              parcel_id: parcel_id,
              area_id: member_area_id,
              member_index: member_index.to_i,
              geometry: geometry,
              declared_area: declared,
              raw_feature: feature,
              raw_geometry: member_json,
              counters: counters
            )
          end
        end

        def member_specs_for(properties)
          value = Util.fetch_any(properties, Publication::MEMBER_LIST_KEYS)
          value.is_a?(Array) ? value : []
        end

        def member_area_id_from_legacy(member_json)
          properties = Util.deep_stringify(member_json["properties"] || {})
          value = Util.fetch_any(properties, Publication::AREA_KEYS)
          value ||= Util.fetch_any(member_json, Publication::AREA_KEYS)
          value ||= member_json["name"] || member_json["id"]
          value.nil? ? nil : value.to_s
        end

        def parse_area(feature, properties, edition, parcel_id, area_id, member_index, geometry_json, records, counters)
          area_id = default_area_id(parcel_id, counters[[edition, parcel_id]]) if area_id.nil?
          geometry = decode(geometry_json)
          records << build_record(
            edition: edition,
            parcel_id: parcel_id,
            area_id: area_id,
            member_index: member_index,
            geometry: geometry,
            declared_area: Util.fetch_any(properties, %w[area declared_area 面积]),
            raw_feature: feature,
            raw_geometry: geometry_json,
            counters: counters
          )
        end

        def default_area_id(parcel_id, index)
          "#{parcel_id}:#{index + 1}"
        end

        def decode(geometry_json)
          return nil if geometry_json.nil?

          @coder.decode(geometry_json)
        end

        def build_record(edition:, parcel_id:, area_id:, member_index:, geometry:, declared_area:, raw_feature:, raw_geometry:, counters:)
          key = [edition, parcel_id, area_id]
          counters[key] += 1
          record_id = "#{edition}/#{parcel_id}/#{area_id}"
          record_id += "##{counters[key]}" if counters[key] > 1
          original = OriginalLocation.new(
            edition: edition,
            parcel_id: parcel_id,
            area_id: area_id,
            member_index: member_index,
            feature_id: raw_feature.is_a?(Hash) ? raw_feature["id"] : nil,
            record_id: record_id
          )
          Record.new(
            id: record_id,
            edition: edition,
            parcel_id: parcel_id,
            area_id: area_id,
            geometry: geometry,
            declared_area: Util.numeric(declared_area),
            member_index: member_index,
            original: original,
            status: :active,
            effective_receipt: 0,
            provenance: [{ "source" => "publication", "edition" => edition, "record_id" => record_id }],
            raw_feature: raw_feature,
            raw_geometry: raw_geometry
          )
        end

        def dominant_edition(records)
          records.map(&:edition).compact.group_by(&:itself).max_by { |_, entries| entries.size }&.first
        end
      end
    end
  end
end
