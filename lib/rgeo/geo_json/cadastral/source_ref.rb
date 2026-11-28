# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Identifies an exact area record in a publication. A member position is
      # stored zero-based; the public view also exposes the one-based position.
      class SourceRef
        EDITION_KEYS = %w[edition edition_id period publication old_edition source_edition 期 刊期].freeze
        PARCEL_KEYS = %w[parcel_id parcel parcel_no parcel_number 宗地号 宗地].freeze
        AREA_KEYS = %w[area_id area_no area_number region_id region_no 区域号 区域].freeze
        MEMBER_INDEX_KEYS = %w[member_index member_no member 成员序号 成员索引].freeze
        MEMBER_POSITION_KEYS = %w[member_position position 成员位置 位置].freeze
        RECORD_KEYS = %w[record_id record record_key revision_id 记录号 记录标识].freeze

        attr_reader :edition, :parcel_id, :member_index, :area_id, :record_id

        def initialize(edition: nil, parcel_id: nil, member_index: nil, area_id: nil, record_id: nil)
          @edition = Util.normalize_edition(edition)
          @parcel_id = normalize_identifier(parcel_id)
          @member_index = normalize_member_index(member_index)
          @area_id = normalize_identifier(area_id)
          @record_id = record_id.nil? ? nil : record_id.to_s
        end

        def self.parse(value, defaults = {})
          defaults = Util.deep_stringify(defaults || {})
          if value.is_a?(SourceRef)
            return new(
              edition: value.edition || defaults["edition"],
              parcel_id: value.parcel_id || Util.fetch_any(defaults, PARCEL_KEYS),
              member_index: value.member_index.nil? ? member_index_from(defaults) : value.member_index,
              area_id: value.area_id || Util.fetch_any(defaults, AREA_KEYS),
              record_id: value.record_id || Util.fetch_any(defaults, RECORD_KEYS)
            )
          end

          case value
          when Hash
            data = Util.deep_stringify(value)
            new(
              edition: Util.fetch_any(data, EDITION_KEYS, Util.fetch_any(defaults, EDITION_KEYS)),
              parcel_id: Util.fetch_any(data, PARCEL_KEYS, Util.fetch_any(defaults, PARCEL_KEYS)),
              member_index: member_index_from(data) || member_index_from(defaults),
              area_id: Util.fetch_any(data, AREA_KEYS, Util.fetch_any(defaults, AREA_KEYS)),
              record_id: Util.fetch_any(data, RECORD_KEYS, Util.fetch_any(defaults, RECORD_KEYS))
            )
          when Array
            new(
              edition: value[0],
              parcel_id: value[1],
              member_index: third_as_member(value[2]),
              area_id: third_as_area(value[2])
            )
          when String
            parse_string(value, defaults)
          else
            new(
              edition: Util.fetch_any(defaults, EDITION_KEYS),
              parcel_id: Util.fetch_any(defaults, PARCEL_KEYS),
              member_index: member_index_from(defaults),
              area_id: Util.fetch_any(defaults, AREA_KEYS),
              record_id: Util.fetch_any(defaults, RECORD_KEYS)
            )
          end
        end

        def self.parse_string(value, defaults)
          stripped = value.strip
          if stripped.start_with?("{")
            begin
              parsed = MultiJson.load(stripped)
              return parse(parsed, defaults)
            rescue MultiJson::ParseError
              nil
            end
          end

          parts = stripped.split(%r{[/#|:]}).reject(&:empty?)
          new(
            edition: parts[0] || Util.fetch_any(defaults, EDITION_KEYS),
            parcel_id: parts[1] || Util.fetch_any(defaults, PARCEL_KEYS),
            member_index: third_as_member(parts[2]) || member_index_from(defaults),
            area_id: third_as_area(parts[2]) || Util.fetch_any(defaults, AREA_KEYS),
            record_id: parts[3] || Util.fetch_any(defaults, RECORD_KEYS)
          )
        end

        def self.third_as_member(value)
          return value if value.is_a?(Integer)
          return nil if value.nil?

          Integer(value)
        rescue ArgumentError, TypeError
          nil
        end

        def self.third_as_area(value)
          return nil if value.nil?
          return nil if third_as_member(value)

          value.to_s
        end

        def self.member_index_from(data)
          index = Util.fetch_any(data, MEMBER_INDEX_KEYS)
          return normalize_member_index(index) unless index.nil?

          position = Util.fetch_any(data, MEMBER_POSITION_KEYS)
          return nil if position.nil?

          normalized = normalize_member_index(position)
          normalized.nil? ? nil : normalized - 1
        end

        def self.normalize_member_index(value)
          return nil if value.nil?
          return value if value.is_a?(Integer)

          Integer(value)
        rescue ArgumentError, TypeError
          nil
        end

        def member_position
          member_index.nil? ? nil : member_index + 1
        end

        def bind(record_id)
          @record_id = record_id.to_s unless record_id.nil?
          self
        end

        def locators?
          !edition.nil? && (!parcel_id.nil? || !area_id.nil? || !member_index.nil? || !record_id.nil?)
        end

        def empty?
          !locators?
        end

        def matches_record?(record, strict_record: true)
          return false if record.nil?
          return false unless edition.nil? || Util.editions_equal?(record.edition, edition)
          return false if strict_record && !record_id.nil? && record.id.to_s != record_id
          return false if !parcel_id.nil? && record.parcel_id.to_s != parcel_id
          return false if !area_id.nil? && record.area_id.to_s != area_id
          return false if !member_index.nil? && record.member_index != member_index

          true
        end

        def matches_locators?(record)
          matches_record?(record, strict_record: false)
        end

        def to_h
          {
            "edition" => edition,
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "member_index" => member_index,
            "member_position" => member_position,
            "record_id" => record_id,
          }
        end

        def to_s
          locator = [edition, parcel_id, area_id || (member_index.nil? ? nil : "member#{member_position}")].compact.join("/")
          record_id ? "#{locator}##{record_id}" : locator
        end

        private

        def normalize_identifier(value)
          value.nil? ? nil : value.to_s
        end

        def normalize_member_index(value)
          self.class.normalize_member_index(value)
        end
      end
    end
  end
end
