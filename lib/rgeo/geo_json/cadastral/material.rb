# frozen_string_literal: true

module RGeo
  module GeoJSON
    module Cadastral
      # A declaration received from the handover sheet. Materials are inert until
      # a resolver evaluates them against a publication state and receipt cut-off.
      class Material
        KIND_KEYS = %w[kind type change_type material_type action 类型 变更类型].freeze
        RECEIPT_KEYS = %w[receipt receipt_no receipt_sequence sequence seq 收件序号 收件号].freeze
        ID_KEYS = %w[id material_id event_id change_id 单号 材料号].freeze
        EXCHANGE_KEYS = %w[exchange_id exchange_no exchange transfer_id swap_id 交换单号].freeze
        HALF_KEYS = %w[half half_id part counterpart copy leg 联 联次].freeze
        SOURCE_KEYS = %w[source source_ref from from_ref origin origin_ref predecessor parent_ref 来源 接续来源 原刊].freeze
        TARGET_KEYS = %w[target target_ref to to_ref destination new new_ref 目标 新刊].freeze
        TARGET_PARCEL_KEYS = %w[target_parcel to_parcel new_parcel target_parcel_id to_parcel_id 目标宗地 新宗地].freeze
        EDITION_KEYS = %w[edition effective_edition target_edition publication_edition new_edition 期 刊期 生效期].freeze
        AREA_KEYS = %w[area_id area_no new_area_id target_area_id new_area region_id region_no 区域号 新区域号].freeze
        GEOMETRY_KEYS = %w[geometry geojson geom 几何].freeze
        CHILDREN_KEYS = %w[children areas new_areas parts split_into 子区域 拆分结果].freeze
        OLD_PARCEL_KEYS = %w[old_parcel source_parcel from_parcel 旧宗地 原宗地].freeze
        MEMBER_INDEX_KEYS = %w[member_index member_no 成员序号 成员索引].freeze
        MEMBER_POSITION_KEYS = %w[member_position position 成员位置 位置].freeze
        RECORD_KEYS = %w[record_id record record_key revision_id 记录号 记录标识].freeze
        CORRECTION_KEYS = %w[correction_id correction_ref errata_id 勘误单号 勘误].freeze
        WITHDRAWAL_KEYS = %w[withdrawal_id withdrawal_ref retract_id 撤回单号 撤回].freeze
        NOTE_KEYS = %w[note notes remark description 备注 说明].freeze
        DECLARED_AREA_KEYS = %w[area declared_area 面积].freeze
        STATUS_KEYS = %w[status state receipt_status completeness 状态 完整性].freeze
        STATUS_ALIASES = {
          "missing" => :missing,
          "incomplete" => :missing,
          "partial" => :missing,
          "missing_counterpart" => :missing_counterpart,
          "awaiting_counterpart" => :missing_counterpart,
          "missing_children" => :missing_children,
          "awaiting_children" => :missing_children,
          "未齐" => :missing,
          "未收齐" => :missing,
          "缺联" => :missing_counterpart,
          "待联" => :missing_counterpart,
          "缺子项" => :missing_children,
          "待拆分明细" => :missing_children,
        }.freeze

        KIND_ALIASES = {
          "exchange" => :exchange_half,
          "transfer" => :exchange_half,
          "swap" => :exchange_half,
          "exchange_half" => :exchange_half,
          "exchangehalf" => :exchange_half,
          "half" => :exchange_half,
          "交换" => :exchange_half,
          "交换联" => :exchange_half,
          "split" => :split,
          "subdivision" => :split,
          "divide" => :split,
          "拆分" => :split,
          "分割" => :split,
          "revoke" => :revocation,
          "revocation" => :revocation,
          "cancel" => :revocation,
          "annul" => :revocation,
          "撤销" => :revocation,
          "注销" => :revocation,
          "correction" => :correction,
          "correct" => :correction,
          "errata" => :correction,
          "勘误" => :correction,
          "correction_withdrawal" => :correction_withdrawal,
          "withdrawal" => :correction_withdrawal,
          "withdraw" => :correction_withdrawal,
          "retract" => :correction_withdrawal,
          "retraction" => :correction_withdrawal,
          "撤回" => :correction_withdrawal,
        }.freeze

        attr_reader :kind, :receipt, :id, :source_refs, :target_refs, :attributes,
                    :raw, :insertion_order, :children

        def initialize(kind:, receipt: nil, id: nil, source_refs: [], target_refs: [],
                       attributes: {}, raw: nil, insertion_order: 0, children: [])
          @kind = kind
          @receipt = receipt.nil? ? nil : Util.sequence(receipt)
          @source_refs = Array(source_refs)
          @target_refs = Array(target_refs)
          @attributes = Util.deep_stringify(attributes || {})
          @raw = Util.deep_dup(raw)
          @insertion_order = insertion_order
          @children = children
          @id = (id || default_id).to_s
        end

        def self.parse(input, defaults = {}, insertion_order: 0)
          data = normalize_input(input)
          return nil unless data.is_a?(Hash)

          defaults = Util.deep_stringify(defaults || {})
          kind = normalize_kind(Util.fetch_any(data, KIND_KEYS, Util.fetch_any(defaults, KIND_KEYS)))
          raise ArgumentError, "unknown cadastral material kind: #{Util.fetch_any(data, KIND_KEYS).inspect}" if kind.nil?

          receipt = Util.fetch_any(data, RECEIPT_KEYS, Util.fetch_any(defaults, RECEIPT_KEYS))
          id = Util.fetch_any(data, ID_KEYS, Util.fetch_any(defaults, ID_KEYS))
          source_data = Util.fetch_any(data, SOURCE_KEYS, Util.fetch_any(defaults, SOURCE_KEYS))
          target_data = Util.fetch_any(data, TARGET_KEYS, Util.fetch_any(defaults, TARGET_KEYS))

          source_defaults = legacy_source_defaults(data, defaults)
          target_defaults = legacy_target_defaults(data, defaults)
          sources = parse_refs(source_data, source_defaults)
          targets = parse_refs(target_data, target_defaults)

          sources = [SourceRef.parse(source_defaults)] if sources.empty? && !source_defaults.empty?
          targets = [SourceRef.parse(target_defaults)] if targets.empty? && !target_defaults.empty?

          attributes = defaults.merge(data).merge(
            "target_parcel" => Util.fetch_any(data, TARGET_PARCEL_KEYS, Util.fetch_any(targets.first&.to_h || {}, %w[parcel_id])),
            "edition" => Util.fetch_any(data, EDITION_KEYS, targets.first&.edition || Util.fetch_any(defaults, EDITION_KEYS)),
            "area_id" => Util.fetch_any(data, AREA_KEYS, targets.first&.area_id),
            "exchange_id" => Util.fetch_any(data, EXCHANGE_KEYS, Util.fetch_any(defaults, EXCHANGE_KEYS)),
            "half" => Util.fetch_any(data, HALF_KEYS, Util.fetch_any(defaults, HALF_KEYS)),
            "geometry" => Util.fetch_any(data, GEOMETRY_KEYS, Util.fetch_any(defaults, GEOMETRY_KEYS)),
            "children" => Util.fetch_any(data, CHILDREN_KEYS, Util.fetch_any(defaults, CHILDREN_KEYS)),
            "correction_id" => Util.fetch_any(data, CORRECTION_KEYS, Util.fetch_any(defaults, CORRECTION_KEYS)),
            "withdrawal_id" => Util.fetch_any(data, WITHDRAWAL_KEYS, Util.fetch_any(defaults, WITHDRAWAL_KEYS)),
            "note" => Util.fetch_any(data, NOTE_KEYS, Util.fetch_any(defaults, NOTE_KEYS))
          )

          children = parse_children(attributes["children"], attributes, defaults)
          new(
            kind: kind,
            receipt: receipt,
            id: id,
            source_refs: sources,
            target_refs: targets,
            attributes: attributes,
            raw: data,
            insertion_order: insertion_order,
            children: children
          )
        end

        def self.expand(input, defaults = {}, insertion_order = 0)
          data = normalize_input(input)
          halves = Util.fetch_any(data, %w[halves legs copies 联次明细], nil)
          return [parse(data, defaults, insertion_order: insertion_order)] if halves.nil?

          exchange_id = Util.fetch_any(data, EXCHANGE_KEYS, "exchange:#{insertion_order}")
          base = data.dup
          Array(halves).each_with_index.map do |half, index|
            merged = base.merge(Util.deep_stringify(half))
            merged.delete("halves")
            merged["kind"] ||= "exchange"
            merged["exchange_id"] ||= exchange_id
            merged["half"] ||= (index + 1).to_s
            merged["receipt"] ||= Util.fetch_any(data, RECEIPT_KEYS)
            parse(merged, defaults, insertion_order: insertion_order + index)
          end
        end

        def self.normalize_input(input)
          if defined?(RGeo::GeoJSON::Feature) && input.is_a?(RGeo::GeoJSON::Feature)
            properties = Util.deep_stringify(input.properties)
            merged = properties
            merged["geometry"] ||= input.geometry&.as_geojson
            merged["id"] ||= input.feature_id if input.feature_id
            return merged
          end

          data = Util.deep_stringify(input)
          if data.is_a?(Hash) && data["type"] == "Feature"
            properties = Util.deep_stringify(data["properties"] || {})
            merged = data.reject { |key, _| key == "properties" }.merge(properties)
            merged["kind"] ||= properties["type"] if properties["type"]
            merged["geometry"] ||= data["geometry"]
            return merged
          end
          data
        end

        def self.normalize_kind(value)
          return value if value.is_a?(Symbol) && KIND_ALIASES.value?(value)
          return KIND_ALIASES[value.to_s.strip.downcase] if value

          nil
        end

        def self.parse_refs(value, defaults)
          case value
          when nil
            []
          when Array
            value.map { |entry| SourceRef.parse(entry, defaults) }
          when String
            [SourceRef.parse_string(value, defaults)]
          else
            [SourceRef.parse(value, defaults)]
          end
        end

        def self.legacy_source_defaults(data, defaults)
          result = Util.deep_stringify(defaults)
          result["edition"] = Util.fetch_any(data, %w[source_edition old_edition from_edition 原刊期], result["edition"])
          result["parcel_id"] = Util.fetch_any(data, OLD_PARCEL_KEYS, result["parcel_id"])
          result["area_id"] = Util.fetch_any(data, %w[source_area_id old_area_id from_area_id], result["area_id"])
          result["member_index"] = Util.fetch_any(data, MEMBER_INDEX_KEYS, result["member_index"])
          result["member_position"] = Util.fetch_any(data, MEMBER_POSITION_KEYS, result["member_position"])
          result["record_id"] = Util.fetch_any(data, RECORD_KEYS, result["record_id"])
          result.compact
        end

        def self.legacy_target_defaults(data, defaults)
          result = {}
          result["edition"] = Util.fetch_any(data, EDITION_KEYS)
          result["parcel_id"] = Util.fetch_any(data, TARGET_PARCEL_KEYS)
          result["area_id"] = Util.fetch_any(data, AREA_KEYS)
          result["record_id"] = Util.fetch_any(data, %w[target_record_id new_record_id])
          result.compact
        end

        def self.parse_children(value, attributes, defaults)
          return [] if value.nil?
          return value.map { |child| normalize_child(child, attributes, defaults) } if value.is_a?(Array)

          [normalize_child(value, attributes, defaults)]
        end

        def self.normalize_child(child, attributes, defaults)
          result = Util.deep_stringify(child)
          if result["type"] == "Feature"
            properties = Util.deep_stringify(result["properties"] || {})
            result = properties.merge(result.reject { |key, _| key == "properties" })
            result["geometry"] ||= Util.fetch_any(child, %w[geometry])
          end
          result["area_id"] ||= Util.fetch_any(result, AREA_KEYS)
          result["declared_area"] ||= Util.fetch_any(result, DECLARED_AREA_KEYS)
          result["edition"] ||= attributes["edition"] || Util.fetch_any(defaults, EDITION_KEYS)
          result["parcel_id"] ||= attributes["target_parcel"] || Util.fetch_any(defaults, TARGET_PARCEL_KEYS)
          result
        end

        def exchange?
          kind == :exchange_half
        end

        def split?
          kind == :split
        end

        def revocation?
          kind == :revocation
        end

        def correction?
          kind == :correction
        end

        def correction_withdrawal?
          kind == :correction_withdrawal
        end

        def exchange_id
          value = attributes["exchange_id"]
          value.nil? ? nil : value.to_s
        end

        def half
          value = attributes["half"]
          value.nil? ? nil : value.to_s
        end

        def source_ref
          source_refs.first
        end

        def target_ref
          target_refs.first
        end

        def effective_edition
          value = attributes["edition"] || target_ref&.edition
          value.nil? ? nil : value.to_s
        end
        alias edition effective_edition

        def target_parcel
          value = attributes["target_parcel"] || target_ref&.parcel_id
          value.nil? ? nil : value.to_s
        end

        def target_area_id
          value = attributes["area_id"] || target_ref&.area_id
          value.nil? ? nil : value.to_s
        end
        alias area_id target_area_id

        def geometry_value
          attributes["geometry"]
        end

        def declared_area
          Util.fetch_any(attributes, DECLARED_AREA_KEYS)
        end

        def correction_id
          value = attributes["correction_id"] || attributes["withdrawal_id"]
          value.nil? ? nil : value.to_s
        end

        def note
          attributes["note"]
        end

        def declared_status
          value = Util.fetch_any(attributes, STATUS_KEYS)
          return nil if value.nil?

          STATUS_ALIASES[value.to_s.strip.downcase] || value.to_s.to_sym
        end

        def missing_counterpart_declared?
          %i[missing missing_counterpart missing_children].include?(declared_status)
        end

        def copy_with(**overrides)
          Material.new(
            kind: overrides.fetch(:kind, kind),
            receipt: overrides.fetch(:receipt, receipt),
            id: overrides.fetch(:id, id),
            source_refs: overrides.fetch(:source_refs, source_refs),
            target_refs: overrides.fetch(:target_refs, target_refs),
            attributes: overrides.fetch(:attributes, attributes),
            raw: overrides.fetch(:raw, raw),
            insertion_order: overrides.fetch(:insertion_order, insertion_order),
            children: overrides.fetch(:children, children)
          )
        end

        def to_h
          {
            "material_id" => id,
            "kind" => kind.to_s,
            "receipt" => receipt,
            "effective_edition" => effective_edition,
            "source_refs" => source_refs.map(&:to_h),
            "target_refs" => target_refs.map(&:to_h),
            "target_parcel" => target_parcel,
            "target_area_id" => target_area_id,
            "exchange_id" => exchange_id,
            "half" => half,
            "correction_id" => correction_id,
            "note" => note,
          }
        end

        private

        def default_id
          prefix = kind.to_s
          swap = attributes["exchange_id"]
          prefix += ":#{swap}" if exchange? && swap
          part = attributes["half"]
          prefix += ":#{part}" if part
          "#{prefix}:#{receipt || 'auto'}:#{insertion_order}"
        end
      end
    end
  end
end
