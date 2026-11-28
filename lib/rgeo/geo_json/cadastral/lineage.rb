# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Query by an original publication location: shows every record derived
      # from that exact source, including superseded history and the current
      # counted descendant.
      class OriginalAreaResult
        attr_reader :edition, :parcel_id, :area_id, :member_index, :receipt

        def initialize(edition:, parcel_id:, area_id:, member_index:, receipt:, records:, statuses:, publication:)
          @edition = edition
          @parcel_id = parcel_id
          @area_id = area_id
          @member_index = member_index
          @receipt = receipt
          @records = records
          @statuses = statuses
          @publication = publication
        end

        def member_position
          member_index.nil? ? nil : member_index + 1
        end

        def records
          @records
        end

        def counted_records
          records.select(&:counted?)
        end

        def current
          @current ||= counted_records.first
        end

        def active
          records.select(&:active?)
        end

        def superseded
          records.select(&:superseded?)
        end

        def revoked
          records.select(&:revoked?)
        end

        def area
          counted_records.sum(&:area)
        end

        def counted?
          !counted_records.empty?
        end

        def geometry
          current&.geometry
        end

        def original_geojson
          return nil unless @publication

          features = @publication.raw_for_area(parcel_id, area_id)
          return features unless features.nil? || features.empty?

          @publication.raw_for_parcel(parcel_id)
        end

        def pending_materials
          @statuses.select(&:pending?)
        end

        def to_h
          {
            "edition" => edition,
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "member_index" => member_index,
            "member_position" => member_position,
            "receipt" => receipt,
            "area" => area,
            "counted" => counted?,
            "records" => records.map(&:to_h),
            "counted_records" => counted_records.map(&:to_h),
            "pending_materials" => pending_materials.map(&:to_h),
            "original_geojson" => original_geojson,
          }
        end

        alias as_json to_h
      end
    end
  end
end
