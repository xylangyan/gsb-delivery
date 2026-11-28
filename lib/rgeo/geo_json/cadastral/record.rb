# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Immutable location in the original publication.
      class OriginalLocation
        attr_reader :edition, :parcel_id, :area_id, :member_index, :feature_id, :record_id

        def initialize(edition:, parcel_id:, area_id:, member_index: nil, feature_id: nil, record_id: nil)
          @edition = Util.normalize_edition(edition)
          @parcel_id = parcel_id.nil? ? nil : parcel_id.to_s
          @area_id = area_id.nil? ? nil : area_id.to_s
          @member_index = member_index
          @feature_id = feature_id
          @record_id = record_id.nil? ? nil : record_id.to_s
        end

        def member_position
          member_index.nil? ? nil : member_index + 1
        end

        def to_h
          {
            "edition" => edition,
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "member_index" => member_index,
            "member_position" => member_position,
            "feature_id" => feature_id,
            "record_id" => record_id,
          }
        end

        alias as_json to_h
      end

      # A single area record at one point in the revision history.
      class Record
        attr_reader :id, :edition, :parcel_id, :area_id, :geometry, :declared_area,
                    :member_index, :original, :status, :effective_receipt,
                    :revision_of, :provenance, :material_id, :raw_feature,
                    :raw_geometry, :retired_by

        def initialize(id:, edition:, parcel_id:, area_id:, geometry: nil, declared_area: nil,
                       member_index: nil, original: nil, status: :active, effective_receipt: nil,
                       revision_of: nil, provenance: [], material_id: nil, raw_feature: nil,
                       raw_geometry: nil, retired_by: nil)
          @id = id.to_s
          @edition = Util.normalize_edition(edition)
          @parcel_id = parcel_id.nil? ? nil : parcel_id.to_s
          @area_id = area_id.nil? ? nil : area_id.to_s
          @geometry = geometry
          @declared_area = declared_area
          @member_index = member_index
          @original = original
          @status = status
          @effective_receipt = effective_receipt
          @revision_of = revision_of
          @provenance = provenance
          @material_id = material_id
          @raw_feature = raw_feature
          @raw_geometry = raw_geometry
          @retired_by = retired_by
        end

        def active?
          status == :active
        end

        def revoked?
          status == :revoked
        end

        def superseded?
          status == :superseded
        end

        def visible?
          status == :active || status == :revoked
        end

        def counted?
          active? && !geometry.nil?
        end

        def area
          declared = Util.numeric(declared_area)
          return declared.to_f unless declared.nil?

          Util.geometry_area(geometry).to_f
        end

        def computed_area
          Util.geometry_area(geometry)&.to_f
        end

        def original_edition
          original&.edition
        end

        def original_parcel_id
          original&.parcel_id
        end

        def original_area_id
          original&.area_id
        end

        def original_member_index
          original&.member_index
        end

        def original_member_position
          original&.member_position
        end

        def original_location
          original
        end

        def member_position
          member_index.nil? ? nil : member_index + 1
        end

        def original_position
          original&.member_position
        end

        def original_feature_id
          original&.feature_id
        end

        def location
          {
            "edition" => edition,
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "member_index" => member_index,
            "member_position" => member_index.nil? ? nil : member_index + 1,
          }
        end

        def with(**changes)
          Record.new(
            id: changes.fetch(:id, id),
            edition: changes.fetch(:edition, edition),
            parcel_id: changes.fetch(:parcel_id, parcel_id),
            area_id: changes.fetch(:area_id, area_id),
            geometry: changes.fetch(:geometry, geometry),
            declared_area: changes.fetch(:declared_area, declared_area),
            member_index: changes.fetch(:member_index, member_index),
            original: changes.fetch(:original, original),
            status: changes.fetch(:status, status),
            effective_receipt: changes.fetch(:effective_receipt, effective_receipt),
            revision_of: changes.fetch(:revision_of, revision_of),
            provenance: changes.fetch(:provenance, provenance),
            material_id: changes.fetch(:material_id, material_id),
            raw_feature: changes.fetch(:raw_feature, raw_feature),
            raw_geometry: changes.fetch(:raw_geometry, raw_geometry),
            retired_by: changes.fetch(:retired_by, retired_by)
          )
        end

        def to_h
          {
            "record_id" => id,
            "edition" => edition,
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "status" => status.to_s,
            "counted" => counted?,
            "area" => area,
            "computed_area" => computed_area,
            "declared_area" => declared_area,
            "geometry" => Util.encode_geometry(geometry, coder) || nil,
            "member_index" => member_index,
            "member_position" => member_position,
            "original_position" => original_position,
            "original" => original&.to_h,
            "revision_of" => revision_of,
            "material_id" => material_id,
            "provenance" => Util.deep_dup(provenance),
          }
        end

        attr_writer :coder

        private

        def coder
          @coder ||= Coder.new
        end
      end
    end
  end
end
