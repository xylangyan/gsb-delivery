# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # The counted area for one parcel at a snapshot, including every visible
      # record and its exact original location.
      class ParcelResult
        attr_reader :parcel_id, :edition, :receipt, :records, :statuses

        def initialize(parcel_id:, edition:, receipt:, records:, statuses:)
          @parcel_id = parcel_id
          @edition = edition
          @receipt = receipt
          @records = records
          @statuses = statuses
        end

        def active_records
          records.select(&:active?)
        end

        def revoked_records
          records.select(&:revoked?)
        end

        def counted_records
          active_records.select(&:counted?)
        end

        def area
          counted_records.sum(&:area)
        end
        alias total_area area

        def pending_materials
          statuses.select(&:pending?)
        end

        def missing_materials
          statuses.select(&:missing_material?)
        end

        def broken_continuations
          statuses.select(&:broken_continuation?)
        end

        def formal_revocations
          statuses.select(&:formal_revocation?)
        end

        def reference
          @reference ||= records.map(&:original).compact.uniq { |original| [original.edition, original.parcel_id, original.area_id, original.member_index] }
        end

        def to_h
          {
            "parcel_id" => parcel_id,
            "edition" => edition,
            "receipt" => receipt,
            "total_area" => area,
            "records" => records.map(&:to_h),
            "statuses" => statuses.map(&:to_h),
            "pending_materials" => pending_materials.map(&:to_h),
            "missing_materials" => missing_materials.map(&:to_h),
            "broken_continuations" => broken_continuations.map(&:to_h),
            "formal_revocations" => formal_revocations.map(&:to_h),
          }
        end

        alias as_json to_h
      end

      # Query view over a single parcel and area, retaining all revisions and the
      # raw publication payloads that produced them.
      class AreaResult
        attr_reader :parcel_id, :area_id, :edition, :receipt, :publication

        def initialize(parcel_id:, area_id:, edition:, receipt:, publication:, snapshot:)
          @parcel_id = parcel_id
          @area_id = area_id
          @edition = edition
          @receipt = receipt
          @publication = publication
          @snapshot = snapshot
        end

        def current
          @current ||= active_records.max_by { |record| [record.effective_receipt || 0, record.id] }
        end

        def active_records
          records.select(&:active?)
        end

        def revoked_records
          records.select(&:revoked?)
        end

        def all_records
          records
        end

        def counted?
          !current.nil? && current.counted?
        end

        def area
          current&.counted? ? current.area : 0.0
        end

        def geometry
          current&.geometry
        end

        def original
          current&.original
        end

        def original_geometry
          return nil unless original

          record = @snapshot.records.find do |candidate|
            candidate.original &&
              Util.editions_equal?(candidate.original.edition, original.edition) &&
              candidate.original.parcel_id.to_s == original.parcel_id.to_s &&
              candidate.original.area_id.to_s == original.area_id.to_s &&
              candidate.original.member_index == original.member_index
          end
          record&.geometry
        end

        def original_geojson
          return nil unless publication && original

          found = publication.raw_for_area(original.parcel_id, original.area_id)
          found = publication.raw_for_parcel(original.parcel_id) if found.nil? || found.empty?
          found
        end

        def records
          @records ||= @snapshot.records.select do |record|
            record.parcel_id.to_s == parcel_id.to_s && record.area_id.to_s == area_id.to_s
          end
        end

        def to_h
          {
            "parcel_id" => parcel_id,
            "area_id" => area_id,
            "edition" => edition,
            "receipt" => receipt,
            "area" => area,
            "counted" => counted?,
            "geometry" => Util.encode_geometry(geometry, Coder.new),
            "original" => original&.to_h,
            "records" => records.map(&:to_h),
            "original_geojson" => original_geojson,
          }
        end

        alias as_json to_h
      end

      # The public cadastral handover query object.
      class Handover
        attr_reader :engine, :geo_factory

        def initialize(publications: [], materials: [], geo_factory: nil)
          @geo_factory = geo_factory || RGeo::Cartesian.preferred_factory
          @coder = Coder.new(geo_factory: @geo_factory)
          @engine = Engine.new(publications: publications, materials: materials, coder: @coder)
        end

        def self.load(publications: [], materials: [], geo_factory: nil)
          new(publications: publications, materials: materials, geo_factory: geo_factory)
        end

        def self.from_json(publications: {}, materials: [], geo_factory: nil)
          publication_list = if publications.is_a?(Hash)
                               publications.map { |edition, document| { edition: edition, geojson: document } }
                             else
                               publications
                             end
          new(publications: publication_list, materials: materials, geo_factory: geo_factory)
        end

        def editions
          engine.editions
        end

        def latest_edition
          editions.last
        end

        def receipts
          engine.receipts
        end

        def latest_receipt
          engine.latest_receipt
        end

        def parcel(parcel_id, edition: :latest, receipt: :latest)
          resolved_edition, resolved_receipt = resolve_options(edition, receipt)
          snapshot = engine.snapshot(edition: resolved_edition, receipt: resolved_receipt)
          records = snapshot.records.select { |record| record.parcel_id.to_s == parcel_id.to_s }
          statuses = snapshot.statuses.select { |status| status_relevant_to_parcel?(status, parcel_id) }
          ParcelResult.new(
            parcel_id: parcel_id.to_s,
            edition: resolved_edition,
            receipt: resolved_receipt,
            records: records,
            statuses: statuses
          )
        end

        def area(parcel_id, area_id, edition: :latest, receipt: :latest)
          resolved_edition, resolved_receipt = resolve_options(edition, receipt)
          snapshot = engine.snapshot(edition: resolved_edition, receipt: resolved_receipt)
          AreaResult.new(
            parcel_id: parcel_id.to_s,
            area_id: area_id.to_s,
            edition: resolved_edition,
            receipt: resolved_receipt,
            publication: engine.publication_for_exact(resolved_edition) || engine.publication(resolved_edition),
            snapshot: snapshot
          )
        end

        def original_area(edition, parcel_id, area_id = nil, member_position: nil, member_index: nil, receipt: :latest)
          resolved_receipt = latest_or(receipt)
          snapshot = engine.snapshot(edition: :all, receipt: resolved_receipt)
          index = member_index
          index = member_position - 1 if index.nil? && !member_position.nil?
          records = snapshot.records.select do |record|
            original = record.original
            next false if original.nil?
            next false unless Util.editions_equal?(original.edition, edition)
            next false unless original.parcel_id.to_s == parcel_id.to_s
            next false if area_id && original.area_id.to_s != area_id.to_s
            next false if !index.nil? && original.member_index != index

            true
          end
          statuses = snapshot.statuses.select do |status|
            status.material.source_refs.any? do |ref|
              Util.editions_equal?(ref.edition, edition) && ref.parcel_id.to_s == parcel_id.to_s &&
                (area_id.nil? || ref.area_id.to_s == area_id.to_s)
            end
          end
          OriginalAreaResult.new(
            edition: Util.normalize_edition(edition),
            parcel_id: parcel_id.to_s,
            area_id: area_id&.to_s,
            member_index: index,
            receipt: resolved_receipt,
            records: records,
            statuses: statuses,
            publication: engine.publication_for_exact(edition) || engine.publication(edition)
          )
        end

        def by_original(edition, parcel_id, area_id = nil, member_position: nil, receipt: :latest)
          original_area(edition, parcel_id, area_id, member_position: member_position, receipt: receipt)
        end
        alias original_by_area by_original
        alias source_area original_area

        # Re-evaluate at a specific receipt without changing defaults.
        def as_of(receipt, edition: :latest)
          SnapshotView.new(self, edition: resolve_options(edition, receipt)[0], receipt: receipt)
        end

        def statuses(edition: :latest, receipt: :latest)
          resolved_edition, resolved_receipt = resolve_options(edition, receipt)
          engine.material_statuses(edition: resolved_edition, receipt: resolved_receipt)
        end

        def pending_materials(edition: :latest, receipt: :latest)
          statuses(edition: edition, receipt: receipt).select(&:pending?)
        end

        def missing_materials(edition: :latest, receipt: :latest)
          statuses(edition: edition, receipt: receipt).select(&:missing_material?)
        end

        def broken_continuations(edition: :latest, receipt: :latest)
          statuses(edition: edition, receipt: receipt).select(&:broken_continuation?)
        end

        def formal_revocations(edition: :latest, receipt: :latest)
          statuses(edition: edition, receipt: receipt).select(&:formal_revocation?)
        end

        def original_geojson(edition)
          engine.raw_publication(edition)
        end

        def records(edition: :latest, receipt: :latest)
          resolved_edition, resolved_receipt = resolve_options(edition, receipt)
          engine.records(edition: resolved_edition, receipt: resolved_receipt)
        end

        private

        def latest_or(receipt)
          if receipt.nil? || receipt == :latest || receipt.to_s == "latest" || receipt.to_s == "最新"
            latest_receipt
          else
            receipt
          end
        end

        # Lightweight receipt-pinned view over the same handover.
        class SnapshotView
          attr_reader :handover, :edition, :receipt

          def initialize(handover, edition:, receipt:)
            @handover = handover
            @edition = edition
            @receipt = receipt
          end

          def parcel(parcel_id)
            handover.parcel(parcel_id, edition: edition, receipt: receipt)
          end

          def area(parcel_id, area_id)
            handover.area(parcel_id, area_id, edition: edition, receipt: receipt)
          end

          def statuses
            handover.statuses(edition: edition, receipt: receipt)
          end

          def pending_materials
            handover.pending_materials(edition: edition, receipt: receipt)
          end

          def missing_materials
            handover.missing_materials(edition: edition, receipt: receipt)
          end

          def broken_continuations
            handover.broken_continuations(edition: edition, receipt: receipt)
          end

          def formal_revocations
            handover.formal_revocations(edition: edition, receipt: receipt)
          end

          def original_area(edition, parcel_id, area_id = nil, member_position: nil)
            handover.original_area(edition, parcel_id, area_id, member_position: member_position, receipt: receipt)
          end
          alias by_original original_area
        end

        def resolve_options(edition, receipt)
          resolved_edition = case edition
                             when nil, :latest, "latest", "最新"
                               latest_edition
                             else
                               edition
                             end
          resolved_receipt =
            if receipt.nil? || receipt == :latest || receipt.to_s == "latest" || receipt.to_s == "最新"
              latest_receipt
            else
              receipt
            end
          [resolved_edition, resolved_receipt]
        end

        def status_relevant_to_parcel?(status, parcel_id)
          material = status.material
          return true if material.target_parcel.to_s == parcel_id.to_s
          return true if material.source_ref&.parcel_id.to_s == parcel_id.to_s

          status.details.values.any? do |value|
            case value
            when Hash
              value.values.any? { |entry| entry.to_s == parcel_id.to_s }
            when Array
              value.flatten.any? { |entry| entry.to_s == parcel_id.to_s }
            else
              value.to_s == parcel_id.to_s
            end
          end
        end
      end
      Query = Handover

    end
  end
end
