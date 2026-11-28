# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Resolution outcome for one handover-sheet declaration at a query point.
      class MaterialStatus
        attr_reader :material, :status, :reason, :details, :effective_edition, :resolved_record_id

        def initialize(material:, status:, reason: nil, details: {}, effective_edition: nil, resolved_record_id: nil)
          @material = material
          @status = status
          @reason = reason
          @details = details
          @effective_edition = effective_edition
          @resolved_record_id = resolved_record_id
        end

        def applied?
          status == :applied
        end

        def pending?
          status == :pending
        end

        def withdrawn?
          status == :withdrawn
        end

        def missing_material?
          reason == :missing_counterpart || reason == :missing_children
        end

        def broken_continuation?
          reason == :continuation_broken || reason == :source_not_found || reason == :target_not_found
        end

        def formal_revocation?
          material.revocation? && applied?
        end

        def to_h
          {
            "material_id" => material.id,
            "kind" => material.kind.to_s,
            "receipt" => material.receipt,
            "status" => status.to_s,
            "reason" => reason&.to_s,
            "effective_edition" => effective_edition,
            "resolved_record_id" => resolved_record_id,
            "exchange_id" => material.exchange_id,
            "half" => material.half,
            "source_refs" => material.source_refs.map(&:to_h),
            "target_refs" => material.target_refs.map(&:to_h),
            "details" => Util.deep_dup(details),
            "note" => material.note,
          }
        end

        alias as_json to_h
      end
    end
  end
end
