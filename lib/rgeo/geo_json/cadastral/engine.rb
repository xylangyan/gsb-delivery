# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # Replays publications and handover materials into immutable per-edition
      # snapshots. A snapshot at receipt N only sees materials received by N.
      #
      # Corrections are retroactive: they are applied to the base publication
      # before dependent changes, so a later correction to an exact source
      # record breaks the exchange/split chain that consumed that record.
      class Engine
        Snapshot = Struct.new(:edition, :records, :statuses, :receipts, keyword_init: true)

        attr_reader :publications, :materials, :coder

        def initialize(publications:, materials:, coder: nil, geo_factory: nil)
          @coder = coder || Coder.new(geo_factory: geo_factory || RGeo::Cartesian.preferred_factory)
          @publications = normalize_publications(publications)
          @materials = normalize_materials(materials)
          @snapshot_cache = {}
        end

        def snapshot(edition: nil, receipt: nil)
          key = [edition_key(edition), receipt.nil? ? :all : Util.sequence_sort_key(receipt)]
          @snapshot_cache[key] ||= build_snapshot(edition: edition, receipt: receipt)
        end

        def material_statuses(edition: nil, receipt: nil)
          snapshot(edition: edition, receipt: receipt).statuses
        end

        def records(edition: nil, receipt: nil)
          snapshot(edition: edition, receipt: receipt).records
        end

        def receipts
          @receipts ||= materials.map(&:receipt).compact.uniq.sort_by { |value| Util.sequence_sort_key(value) }
        end

        def latest_receipt
          receipts.last
        end

        def editions
          records_by_edition.keys.sort_by { |edition| [Util.edition_rank(edition) || Float::INFINITY, edition.to_s] }
        end

        def publication(edition)
          return nil if edition.nil?

          publications.find { |candidate| Util.editions_equal?(candidate.edition, edition) }
        end

        def publication_for_exact(edition)
          publications.find { |candidate| Util.normalize_edition(candidate.edition) == Util.normalize_edition(edition) }
        end

        def records_by_edition
          @records_by_edition ||= begin
            result = {}
            publications.each do |publication_entry|
              result[publication_entry.edition] ||= []
              result[publication_entry.edition].concat(publication_entry.records)
            end
            materials.each do |material|
              edition = material.effective_edition
              result[edition] ||= [] if edition
            end
            result
          end
        end

        def raw_publication(edition)
          publication(edition)&.raw
        end

        private

        def normalize_publications(input)
          return [] if input.nil?
          return [input] if input.is_a?(Publication)

          if input.is_a?(Hash)
            return [load_publication(input)] if publication_hash?(input) || geojson_document?(input)
            return input.map { |edition, document| load_publication(document, edition: edition) }
          end

          Array(input).map { |entry| load_publication(entry) }
        end

        def load_publication(entry, edition: nil)
          return entry if entry.is_a?(Publication)
          return Publication.load(entry, edition: edition, coder: coder) unless entry.is_a?(Hash)

          wrapper_edition = Util.fetch_any(entry, %w[edition edition_id period 期 刊期]) || edition
          if publication_hash?(entry)
            value = Util.fetch_any(entry, %w[publication geojson document])
            Publication.load(value, edition: wrapper_edition, coder: coder)
          else
            Publication.load(entry, edition: wrapper_edition, coder: coder)
          end
        end

        def geojson_document?(entry)
          return false unless entry.is_a?(Hash)

          entry["type"] == "FeatureCollection" || entry["type"] == "Feature" ||
            entry.key?("features") || entry.key?("geometries")
        end

        def publication_hash?(entry)
          (entry.key?(:publication) || entry.key?("publication") ||
            entry.key?(:geojson) || entry.key?("geojson") ||
            entry.key?(:document) || entry.key?("document")) &&
            (entry.key?(:edition) || entry.key?("edition") || entry.key?(:edition_id) || entry.key?("edition_id"))
        end

        def normalize_materials(input)
          list = []
          material_entries(input).each_with_index do |entry, index|
            list.concat(Material.expand(entry, {}, index * 10))
          end
          list.each_with_index.map do |material, index|
            material.copy_with(insertion_order: index)
          end.sort_by { |material| [Util.sequence_sort_key(material.receipt || 0), material.insertion_order] }
        end

        def material_entries(input)
          return [] if input.nil?

          if input.is_a?(Hash)
            wrapped = Util.fetch_any(input, %w[materials changes declarations handover 材料 变更])
            return material_entries(wrapped) unless wrapped.nil?
            return [input] if material_hash?(input)

            return input.map do |receipt, value|
              next value unless value.is_a?(Hash)

              value.merge("receipt" => receipt) unless Util.fetch_any(value, %w[receipt receipt_no receipt_sequence sequence seq 收件序号 收件号])
            end.compact
          end

          if defined?(RGeo::GeoJSON::FeatureCollection) && input.is_a?(RGeo::GeoJSON::FeatureCollection)
            return input.to_a
          end

          Array(input)
        end

        def material_hash?(entry)
          Util.fetch_any(entry, %w[kind type change_type material_type action 类型 变更类型]) ||
            entry.key?("halves") || entry.key?("children")
        end

        def edition_key(edition)
          return :all if edition.nil? || edition == :all || %w[all * 最新 latest].include?(edition.to_s)

          Util.normalize_edition(edition)
        end

        def edition_rank(edition)
          Util.edition_rank(edition)
        end

        def edition_included?(candidate, target)
          return true if target == :all
          return true if candidate.nil?

          candidate_rank = edition_rank(candidate)
          target_rank = edition_rank(target)
          return Util.editions_equal?(candidate, target) if candidate_rank.nil? || target_rank.nil?

          candidate_rank = candidate_rank.to_i if candidate_rank.is_a?(String)
          target_rank = target_rank.to_i if target_rank.is_a?(String)
          candidate_rank <= target_rank
        end

        def receipt_at_or_before?(material, cutoff)
          Util.sequence_lte?(material.receipt || 0, cutoff)
        end

        def build_snapshot(edition:, receipt:)
          target = edition_key(edition)
          cutoff = receipt

          base_state, base_statuses = build_base_state(target, cutoff)
          state = base_state.transform_values(&:dup)
          statuses = base_statuses.dup
          applied_exchanges = {}
          status_by_material = statuses.each_with_object({}) { |status, memo| memo[status.material.id] = status }

          eligible_materials(cutoff, target).each do |material|
            next if material.correction? || material.correction_withdrawal?
            next if status_by_material.key?(material.id)

            if material.exchange?
              status_list = evaluate_exchange(material, state, eligible_materials(cutoff, target), applied_exchanges)
              status_list.each { |status| status_by_material[status.material.id] = status }
            elsif material.split?
              status = evaluate_split(material, state)
              status_by_material[material.id] = status
            elsif material.revocation?
              status = evaluate_revocation(material, state)
              status_by_material[material.id] = status
            end
          end

          statuses = status_by_material.values.sort_by { |status| [Util.sequence_sort_key(status.material.receipt || 0), status.material.insertion_order] }
          records = state.values.flatten.select { |record| record.active? || record.revoked? || record.superseded? }
          Snapshot.new(edition: target, records: records, statuses: statuses, receipts: receipts_up_to(cutoff))
        end

        def receipts_up_to(cutoff)
          return receipts if cutoff.nil?

          receipts.select { |value| Util.sequence_lte?(value, cutoff) }
        end

        # A publication edition that is the target of a handover material is
        # activated by that material, not by blindly trusting the published
        # feature. Editions without such materials are ordinary base issues.
        def base_publication?(publication_entry)
          edition = publication_entry.edition
          return true if edition.nil?

          materials.none? do |material|
            material_edition = material.effective_edition
            !material_edition.nil? && Util.editions_equal?(material_edition, edition)
          end
        end

        def eligible_materials(cutoff, target)
          materials.select do |material|
            next false unless receipt_at_or_before?(material, cutoff)

            edition_included?(material.effective_edition, target)
          end
        end

        def build_base_state(target, cutoff)
          state = {}
          publications
            .select { |publication_entry| base_publication?(publication_entry) && edition_included?(publication_entry.edition, target) }
            .sort_by { |publication_entry| edition_rank(publication_entry.edition) || 0 }
            .each do |publication_entry|
              key = publication_entry.edition.to_s
              state[key] ||= []
              state[key] = state[key] + publication_entry.records.map(&:dup)
            end

          statuses = []
          status_by_id = {}
          corrections = {}
          materials.select do |material|
            (material.correction? || material.correction_withdrawal?) &&
              receipt_at_or_before?(material, cutoff) &&
              edition_included?(material.effective_edition, target)
          end.each do |material|
            if material.correction?
              status = apply_correction_to_base(material, state, corrections)
              status_by_id[material.id] = status
              statuses << status
            else
              status = apply_withdrawal_to_base(material, state, corrections)
              target_correction = find_correction_material(material)
              if target_correction && status_by_id[target_correction.id]
                original_status = status_by_id[target_correction.id]
                status_by_id[target_correction.id] = MaterialStatus.new(
                  material: original_status.material,
                  status: :withdrawn,
                  reason: :correction_withdrawn,
                  effective_edition: original_status.effective_edition,
                  resolved_record_id: original_status.resolved_record_id,
                  details: original_status.details.merge("withdrawn_by" => material.id)
                )
              end
              status_by_id[material.id] = status
              statuses << status
            end
          end

          statuses = statuses.map { |status| status_by_id[status.material.id] || status }
          [state, statuses]
        end

        def apply_correction_to_base(material, state, corrections)
          source_record = resolve_source(material, state, allow_revision: true)
          if source_record.nil?
            locator = locate_by_locators(material, state)
            reason = locator ? :continuation_broken : :source_not_found
            details = { "source_ref" => material.source_ref&.to_h }
            details["resolved_record_id"] = locator.id if locator
            return MaterialStatus.new(material: material, status: :pending, reason: reason, details: details)
          end

          geometry = material.geometry_value.nil? ? source_record.geometry : coder.decode(material.geometry_value)
          declared = Util.numeric(material.declared_area)
          declared = Util.geometry_area(geometry)&.to_f if declared.nil? && !material.geometry_value.nil?
          revision = source_record.with(
            id: next_revision_id(source_record),
            edition: source_record.edition,
            parcel_id: material.target_parcel || source_record.parcel_id,
            area_id: material.target_area_id || source_record.area_id,
            geometry: geometry,
            declared_area: declared.nil? ? source_record.declared_area : declared,
            status: :active,
            effective_receipt: material.receipt,
            revision_of: source_record.revision_of || source_record.id,
            material_id: material.id,
            provenance: source_record.provenance + [{ "source" => "correction", "material_id" => material.id, "receipt" => material.receipt }]
          )
          superseded_source = source_record.with(
            status: :superseded,
            geometry: nil,
            effective_receipt: material.receipt,
            retired_by: material.id,
            provenance: source_record.provenance + [{ "source" => "retirement", "material_id" => material.id, "receipt" => material.receipt }]
          )
          replace_record(state, source_record.edition, superseded_source)
          append_record(state, revision)
          corrections[material.id] = {
            "previous" => source_record,
            "revision_id" => revision.id,
            "replaced_id" => source_record.id,
          }
          MaterialStatus.new(
            material: material,
            status: :applied,
            effective_edition: material.effective_edition,
            resolved_record_id: source_record.id,
            details: { "replaced_record_id" => source_record.id, "revision_record_id" => revision.id, "area_id" => revision.area_id }
          )
        end

        def apply_withdrawal_to_base(material, state, corrections)
          target = find_correction_material(material)
          return MaterialStatus.new(material: material, status: :pending, reason: :withdrawal_target_not_found, details: { "correction_id" => material.correction_id }) if target.nil?

          entry = corrections[target.id]
          if entry.nil?
            return MaterialStatus.new(
              material: material,
              status: :withdrawn,
              effective_edition: material.effective_edition,
              details: { "correction_id" => target.id, "applied" => false }
            )
          end

          revision = find_record(state, entry["revision_id"])
          previous = entry["previous"]
          if revision && previous
            replace_record(state, revision.edition, revision.with(status: :superseded, geometry: nil))
            append_record(state, previous.with(status: :active))
          end
          corrections.delete(target.id)
          MaterialStatus.new(
            material: material,
            status: :applied,
            effective_edition: material.effective_edition,
            resolved_record_id: entry["revision_id"],
            details: { "correction_id" => target.id, "withdrawn_record_id" => entry["revision_id"], "restored_record_id" => previous&.id }
          )
        end

        def evaluate_exchange(material, state, eligible, applied_exchanges)
          return [] if applied_exchanges.key?(material.exchange_id)
          return [MaterialStatus.new(material: material, status: :pending, reason: :missing_exchange_id)] if material.exchange_id.nil?

          group = eligible.select { |candidate| candidate.exchange? && candidate.exchange_id == material.exchange_id }
          declared_missing = group.find(&:missing_counterpart_declared?)
          if declared_missing
            applied_exchanges[material.exchange_id] = :pending
            return group.map do |candidate|
              MaterialStatus.new(material: candidate, status: :pending, reason: :missing_counterpart, details: { "exchange_id" => material.exchange_id, "declared_status" => declared_missing.declared_status.to_s })
            end
          end
          if group.size < 2
            status = MaterialStatus.new(
              material: material,
              status: :pending,
              reason: :missing_counterpart,
              details: { "exchange_id" => material.exchange_id, "received_halves" => group.map(&:half).compact, "expected_halves" => 2 }
            )
            applied_exchanges[material.exchange_id] = :pending
            return group.map { |candidate| MaterialStatus.new(material: candidate, status: :pending, reason: :missing_counterpart, details: status.details) }
          end

          pair = pair_halves(group)
          if pair.nil? || pair.size < 2
            applied_exchanges[material.exchange_id] = :pending
            return group.map do |candidate|
              MaterialStatus.new(material: candidate, status: :pending, reason: :missing_counterpart, details: { "exchange_id" => material.exchange_id })
            end
          end

          sources = pair.map { |candidate| resolve_source(candidate, state, allow_revision: false) }
          if sources.any?(&:nil?)
            applied_exchanges[material.exchange_id] = :pending
            return pair.map do |candidate|
              resolved = resolve_source(candidate, state, allow_revision: false)
              locator = resolved || locate_by_locators(candidate, state)
              reason = locator ? :continuation_broken : :source_not_found
              details = { "exchange_id" => candidate.exchange_id, "source_ref" => candidate.source_ref&.to_h }
              details["resolved_record_id"] = locator.id if locator
              MaterialStatus.new(
                material: candidate,
                status: :pending,
                reason: reason,
                details: details
              )
            end
          end

          broken = pair.reject { |candidate| source_matches_exact?(candidate, state) }
          unless broken.empty?
            applied_exchanges[material.exchange_id] = :pending
            return pair.map do |candidate|
              MaterialStatus.new(
                material: candidate,
                status: :pending,
                reason: :continuation_broken,
                details: { "exchange_id" => candidate.exchange_id, "source_ref" => candidate.source_ref&.to_h }
              )
            end
          end

          targets = pair.each_with_index.map do |candidate, index|
            counterpart_source = sources[(index + 1) % 2]
            build_target_record(candidate, sources[index], counterpart_source)
          end
          retired = pair.each_with_index.map { |candidate, index| retire(sources[index], candidate) }

          retired.each { |record| replace_record(state, record.edition, record) }
          targets.each do |record|
            retire_conflicts(state, record)
            append_record(state, record)
          end

          applied_exchanges[material.exchange_id] = :applied
          pair.map do |candidate|
            candidate_source = sources[pair.index(candidate)]
            candidate_target = targets[pair.index(candidate)]
            MaterialStatus.new(
              material: candidate,
              status: :applied,
              effective_edition: candidate.effective_edition,
              resolved_record_id: candidate_source.id,
              details: {
                "exchange_id" => candidate.exchange_id,
                "source_record_id" => candidate_source.id,
                "target_record_id" => candidate_target.id,
                "paired_material_id" => pair.find { |other| other.id != candidate.id }&.id,
                "atomic_group" => pair.map(&:id),
              }
            )
          end
        end

        def pair_halves(group)
          by_half = group.group_by(&:half)
          return group.first(2) if by_half.keys == [nil] || by_half.size == 1 && by_half.key?(nil)

          if by_half.size >= 2
            first_key, second_key = by_half.keys.first(2)
            [by_half[first_key].first, by_half[second_key].first]
          else
            group.first(2)
          end
        end

        def evaluate_split(material, state)
          source_record = resolve_source(material, state, allow_revision: false)
          if source_record.nil?
            predecessor = expected_predecessor(material)
            locator = locate_by_locators(material, state)
            details = { "source_ref" => material.source_ref&.to_h }
            if predecessor
              details["predecessor_material_id"] = predecessor.id
              return MaterialStatus.new(material: material, status: :pending, reason: :continuation_broken, details: details)
            end
            details["resolved_record_id"] = locator.id if locator
            reason = locator ? :continuation_broken : :source_not_found
            return MaterialStatus.new(material: material, status: :pending, reason: reason, details: details)
          end
          unless source_matches_exact?(material, state, source_record)
            return MaterialStatus.new(material: material, status: :pending, reason: :continuation_broken, details: { "source_ref" => material.source_ref&.to_h, "resolved_record_id" => source_record.id })
          end

          children = material.children
          if %i[missing missing_children].include?(material.declared_status)
            return MaterialStatus.new(material: material, status: :pending, reason: :missing_children, details: { "declared_status" => material.declared_status.to_s })
          end
          return MaterialStatus.new(material: material, status: :pending, reason: :missing_children) if children.empty?

          missing = children.reject { |child| Util.present?(Util.fetch_any(child, %w[area_id area_no region_id 区域号])) }
          return MaterialStatus.new(material: material, status: :pending, reason: :missing_children, details: { "missing_children" => missing }) unless missing.empty?

          child_records = children.map { |child| build_child_record(material, source_record, child) }
          retired = retire(source_record, material)
          replace_record(state, retired.edition, retired)
          child_records.each do |record|
            retire_conflicts(state, record)
            append_record(state, record)
          end

          MaterialStatus.new(
            material: material,
            status: :applied,
            effective_edition: material.effective_edition,
            resolved_record_id: source_record.id,
            details: {
              "source_record_id" => source_record.id,
              "child_record_ids" => child_records.map(&:id),
              "child_areas" => child_records.map { |record| [record.area_id, record.area] },
            }
          )
        end

        def evaluate_revocation(material, state)
          source_record = resolve_source(material, state, allow_revision: false)
          if source_record.nil?
            locator = locate_by_locators(material, state)
            reason = locator ? :continuation_broken : :source_not_found
            details = { "source_ref" => material.source_ref&.to_h }
            details["resolved_record_id"] = locator.id if locator
            return MaterialStatus.new(material: material, status: :pending, reason: reason, details: details)
          end
          unless source_matches_exact?(material, state, source_record)
            return MaterialStatus.new(material: material, status: :pending, reason: :continuation_broken, details: { "source_ref" => material.source_ref&.to_h, "resolved_record_id" => source_record.id })
          end
          if source_record.revoked?
            return MaterialStatus.new(material: material, status: :pending, reason: :already_revoked, details: { "record_id" => source_record.id })
          end

          revoked = source_record.with(
            edition: material.effective_edition || source_record.edition,
            status: :revoked,
            geometry: nil,
            effective_receipt: material.receipt,
            material_id: material.id,
            retired_by: material.id,
            provenance: source_record.provenance + [{ "source" => "revocation", "material_id" => material.id, "receipt" => material.receipt }]
          )
          replace_record(state, source_record.edition, revoked)

          MaterialStatus.new(
            material: material,
            status: :applied,
            effective_edition: material.effective_edition,
            resolved_record_id: source_record.id,
            details: { "record_id" => source_record.id, "revoked" => true, "geometry" => nil }
          )
        end

        def resolve_source(material, state, allow_revision:)
          ref = material.source_ref
          return nil if ref.nil?

          all_records = state.values.flatten
          edition_records = if ref.edition
                              all_records.select { |record| Util.editions_equal?(record.edition, ref.edition) }
                            else
                              all_records
                            end

          candidates = edition_records.select do |record|
            next false unless record.active?
            next false unless ref.matches_record?(record)
            next false if !allow_revision && record.revision_of

            true
          end
          return candidates.first if candidates.size == 1

          locator_candidates = edition_records.select do |record|
            next false unless record.active?
            next false unless ref.matches_locators?(record)
            next false if !allow_revision && record.revision_of

            true
          end
          return locator_candidates.first if locator_candidates.size == 1

          if edition_records.empty? && ref.edition
            generic = all_records.select do |record|
              next false unless record.active?
              next false unless ref.matches_locators?(record)
              next false if !allow_revision && record.revision_of

              true
            end
            return generic.first if generic.size == 1
          end

          nil
        end

        def locate_by_locators(material, state)
          ref = material.source_ref
          return nil if ref.nil?

          candidates = state.values.flatten.select { |record| ref.matches_locators?(record) }
          active = candidates.select(&:active?)
          return active.first if active.size == 1
          return candidates.first if candidates.size == 1

          nil
        end

        def expected_predecessor(material)
          ref = material.source_ref
          return nil if ref.nil?

          materials.find do |candidate|
            next false if candidate.id == material.id

            candidate.target_refs.any? { |target| !target.empty? && ref.matches_locators?(target) }
          end
        end

        def source_matches_exact?(material, state, resolved = nil)
          ref = material.source_ref
          return true if ref.nil? || ref.empty?

          resolved ||= resolve_source(material, state, allow_revision: false)
          return false if resolved.nil?

          return true if ref.record_id && resolved.id.to_s == ref.record_id

          if ref.edition
            return false unless Util.editions_equal?(resolved.edition, ref.edition)
          end
          return false if ref.parcel_id && resolved.parcel_id.to_s != ref.parcel_id
          return false if ref.area_id && resolved.area_id.to_s != ref.area_id
          if !ref.member_index.nil?
            member = resolved.member_index || resolved.original_member_index
            return false unless member == ref.member_index
          end

          true
        end

        def build_target_record(material, source_record, counterpart_source = nil)
          area_id = material.target_area_id || source_record.area_id
          parcel_id = material.target_parcel || counterpart_source&.parcel_id || source_record.parcel_id
          target = target_publication_record(material.effective_edition, parcel_id, area_id)
          geometry = if material.geometry_value
                       coder.decode(material.geometry_value)
                     elsif target&.geometry
                       target.geometry
                     else
                       source_record.geometry
                     end
          declared = Util.numeric(material.declared_area)
          declared ||= target&.declared_area
          declared ||= source_record.declared_area
          record_id = "#{material.effective_edition}/#{parcel_id}/#{area_id}:#{material.id}"
          Record.new(
            id: record_id,
            edition: material.effective_edition,
            parcel_id: parcel_id,
            area_id: area_id,
            geometry: geometry,
            declared_area: declared,
            member_index: nil,
            original: source_record.original,
            status: :active,
            effective_receipt: material.receipt,
            material_id: material.id,
            provenance: source_record.provenance + [{ "source" => "exchange", "material_id" => material.id, "receipt" => material.receipt }]
          )
        end

        def target_publication_record(edition, parcel_id, area_id)
          return nil if edition.nil? || parcel_id.nil? || area_id.nil?

          publication = publication_for_exact(edition) || publication(edition)
          return nil if publication.nil?

          candidates = publication.records.select do |record|
            record.parcel_id.to_s == parcel_id.to_s && record.area_id.to_s == area_id.to_s
          end
          candidates.first
        end

        def build_child_record(material, source_record, child)
          area_id = Util.fetch_any(child, %w[area_id area_no region_id 区域号]).to_s
          parcel_id = Util.fetch_any(child, %w[parcel_id parcel_no 宗地号]) || material.target_parcel || source_record.parcel_id
          target = target_publication_record(material.effective_edition, parcel_id, area_id)
          geometry_json = Util.fetch_any(child, %w[geometry geojson geom 几何])
          geometry = if geometry_json
                       coder.decode(geometry_json)
                     elsif target&.geometry
                       target.geometry
                     else
                       source_record.geometry
                     end
          declared = Util.numeric(Util.fetch_any(child, %w[area declared_area 面积]))
          declared ||= target&.declared_area
          Record.new(
            id: "#{material.effective_edition}/#{parcel_id}/#{area_id}:#{material.id}",
            edition: material.effective_edition,
            parcel_id: parcel_id.to_s,
            area_id: area_id,
            geometry: geometry,
            declared_area: declared,
            member_index: nil,
            original: source_record.original,
            status: :active,
            effective_receipt: material.receipt,
            material_id: material.id,
            provenance: source_record.provenance + [{ "source" => "split", "material_id" => material.id, "receipt" => material.receipt }]
          )
        end

        def retire(record, material)
          record.with(
            status: :superseded,
            geometry: nil,
            effective_receipt: material.receipt,
            retired_by: material.id,
            provenance: record.provenance + [{ "source" => "retirement", "material_id" => material.id, "receipt" => material.receipt }]
          )
        end

        def retire_conflicts(state, incoming)
          state.each_value do |list|
            list.each_with_index do |existing, index|
              next if existing.id == incoming.id
              next unless existing.active?
              next unless existing.edition.to_s == incoming.edition.to_s
              next unless existing.parcel_id == incoming.parcel_id && existing.area_id == incoming.area_id

              list[index] = existing.with(
                status: :superseded,
                geometry: nil,
                retired_by: incoming.material_id
              )
            end
          end
        end

        def next_revision_id(record)
          "#{record.id}~rev"
        end

        def append_record(state, record)
          list = state[record.edition.to_s] ||= []
          list << record
        end

        def replace_record(state, _edition, record)
          state.each_value do |list|
            list.reject! { |existing| existing.id == record.id }
          end
          append_record(state, record)
        end

        def find_record(state, record_id)
          state.values.flatten.find { |record| record.id == record_id }
        end

        def find_correction_material(withdrawal)
          value = withdrawal.correction_id
          if value
            found = materials.find { |candidate| candidate.correction? && candidate.id.to_s == value.to_s }
            return found if found
            found = materials.find { |candidate| candidate.correction? && candidate.correction_id.to_s == value.to_s }
            return found if found
          end

          withdrawal.source_refs.each do |ref|
            found = materials.reverse.find { |candidate| candidate.correction? && candidate.source_ref && ref.matches_locators?(candidate.source_ref) }
            return found if found
          end
          nil
        end
      end
    end
  end
end
