# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Internal value helpers shared by the cadastral reader.
      module Util
        module_function

        def deep_stringify(value)
          case value
          when Hash
            value.each_with_object({}) do |(key, entry), result|
              result[key.to_s] = deep_stringify(entry)
            end
          when Array
            value.map { |entry| deep_stringify(entry) }
          else
            value
          end
        end

        def deep_dup(value)
          case value
          when Hash
            value.each_with_object({}) { |(key, entry), result| result[key] = deep_dup(entry) }
          when Array
            value.map { |entry| deep_dup(entry) }
          when String
            value.dup
          else
            value
          end
        end

        def fetch_any(hash, keys, default = nil)
          return default unless hash.is_a?(Hash)

          keys.each do |key|
            return hash[key] if hash.key?(key)
            string_key = key.to_s
            return hash[string_key] if hash.key?(string_key)
            symbol_key = string_key.to_sym
            return hash[symbol_key] if hash.key?(symbol_key)
          end
          default
        end

        CHINESE_DIGITS = {
          "零" => 0, "一" => 1, "二" => 2, "两" => 2, "三" => 3, "四" => 4,
          "五" => 5, "六" => 6, "七" => 7, "八" => 8, "九" => 9,
        }.freeze

        ROMAN_DIGITS = {
          "i" => 1, "ii" => 2, "iii" => 3, "iv" => 4, "v" => 5,
          "vi" => 6, "vii" => 7, "viii" => 8, "ix" => 9, "x" => 10,
        }.freeze

        def normalize_edition(value)
          value.nil? ? nil : value.to_s
        end

        def editions_equal?(left, right)
          return true if left.nil? || right.nil?

          left_rank = edition_rank(left)
          right_rank = edition_rank(right)
          return left_rank == right_rank if left_rank && right_rank

          normalize_edition(left) == normalize_edition(right)
        end

        def edition_rank(value)
          return nil if value.nil?
          return value if value.is_a?(Integer)
          return value.to_i if value.is_a?(Float) && value.to_i == value

          text = value.to_s.strip
          return text.to_i if text.match?(/\A\d+\z/)
          return nil if text.empty?

          compact = text.gsub(/[第期刊\s]/, "")
          return ROMAN_DIGITS[compact.downcase] if ROMAN_DIGITS.key?(compact.downcase)
          return chinese_number(compact) if compact.match?(/\A[零一二两三四五六七八九十百]+\z/)

          nil
        end

        def chinese_number(text)
          return CHINESE_DIGITS[text] if CHINESE_DIGITS.key?(text)

          total = 0
          current = 0
          text.each_char do |char|
            if char == "十"
              current = 1 if current == 0
              total += current * 10
              current = 0
            elsif char == "百"
              current = 1 if current == 0
              total += current * 100
              current = 0
            elsif CHINESE_DIGITS.key?(char)
              current = CHINESE_DIGITS[char]
            else
              return nil
            end
          end
          total + current
        end

        def present?(value)
          !(value.nil? || (value.respond_to?(:empty?) && value.empty?))
        end

        def numeric(value)
          return nil if value.nil?
          return value if value.is_a?(Numeric)
          return nil if value.is_a?(String) && !value.strip.match?(/\A[-+]?\d+(\.\d+)?\z/)

          Float(value)
        rescue ArgumentError, TypeError
          nil
        end

        def sequence(value)
          return value if value.is_a?(Integer)

          integer = Integer(value)
          integer
        rescue ArgumentError, TypeError
          value.to_s
        end

        def sequence_lte?(left, right)
          return true if right.nil?

          (sequence_sort_key(left) <=> sequence_sort_key(right)) <= 0
        end

        def sequence_sort_key(value)
          number = Integer(value)
          [0, number, ""]
        rescue ArgumentError, TypeError
          [1, 0, value.to_s]
        end

        def geojson_object?(value)
          defined?(RGeo::GeoJSON::Feature) && value.is_a?(RGeo::GeoJSON::Feature) ||
            defined?(RGeo::GeoJSON::FeatureCollection) && value.is_a?(RGeo::GeoJSON::FeatureCollection)
        end

        def parse_geometry(value, coder)
          return nil if value.nil?
          return value unless value.is_a?(Hash) || value.is_a?(String)

          coder.decode(value)
        end

        def encode_geometry(geometry, coder)
          return nil if geometry.nil?

          coder.encode(geometry)
        end

        def geometry_area(geometry)
          return nil if geometry.nil?

          area = geometry.area
          return area if area

          area_for_type(geometry)
        rescue RGeo::Error::UnsupportedOperation, NotImplementedError, NoMethodError
          area_for_type(geometry)
        end

        def area_for_type(geometry)
          case geometry
          when RGeo::Feature::Polygon
            ring_area(geometry.exterior_ring).to_f -
              geometry.interior_rings.sum { |ring| ring_area(ring).to_f }
          when RGeo::Feature::MultiPolygon, RGeo::Feature::GeometryCollection
            geometry.sum { |member| geometry_area(member).to_f }
          end
        end

        def ring_area(ring)
          return 0.0 if ring.nil?

          points = ring.respond_to?(:points) ? ring.points : ring.to_a
          return 0.0 if points.size < 3

          total = 0.0
          points.each_with_index do |point, index|
            following = points[(index + 1) % points.size]
            total += (point.x * following.y) - (following.x * point.y)
          end
          total.abs / 2.0
        end

        def ring_points(ring)
          ring.respond_to?(:points) ? ring.points : ring.to_a
        end
      end
    end
  end
end
