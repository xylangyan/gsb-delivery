# frozen_string_literal: true

require_relative "dimension"
require_relative "signoff"
require_relative "builder"

module InspectionReport
  # 题面 canonical 场景：
  #   首末点 (1,2,90,100)/(5,7,99,140) 对应第一段 SEG-A，实际里程 100~140；
  #   第二段 SEG-B 实测里程 160~180；
  #   补签中出现同名同平面范围、拟把 SEG-A 里程扩到 160 的抄件；
  #   真正获准的补签只更正 SEG-RANGE 签认区间并补 SEG-NOH 缺测、更正 SEG-OVER 超限原值；
  #   另有 1000 个千工位批工位全部通过，补签不涉及它们，既签明细须原样保持。
  module DemoScenario
    module_function

    SHIFT = "2026-12-11 早班"
    V1_AT = "2026-12-11T08:30:00Z"
    V2_AT = "2026-12-11T17:00:00Z"
    APPROVAL_ID = "APPR-GSB1109-62430"

    EXPECTED_V1_COUNTS = { "total" => 1006, "pass" => 1003, "pending" => 1, "returned" => 2 }.freeze
    EXPECTED_V2_COUNTS = { "total" => 1006, "pass" => 1006, "pending" => 0, "returned" => 0 }.freeze
    CHANGED_SEGMENTS = %w[SEG-NOH SEG-OVER SEG-RANGE].freeze
    BULK_STATION_COUNT = 1000

    def anchor_points
      [
        { "id" => "P-A1", "station" => "ST-101", "segment" => "SEG-A", "name" => "一号轨段",
          "x" => 1, "y" => 2, "height" => 90, "mileage" => 100 },
        { "id" => "P-A2", "station" => "ST-101", "segment" => "SEG-A", "name" => "一号轨段",
          "x" => 5, "y" => 7, "height" => 99, "mileage" => 140 }
      ]
    end

    def special_points_v1
      [
        *anchor_points,
        { "id" => "P-B1", "station" => "ST-102", "segment" => "SEG-B", "name" => "二号轨段",
          "x" => 2, "y" => 3, "height" => 91, "mileage" => 160 },
        { "id" => "P-B2", "station" => "ST-102", "segment" => "SEG-B", "name" => "二号轨段",
          "x" => 6, "y" => 8, "height" => 98, "mileage" => 180 },
        { "id" => "P-P1", "station" => "ST-201", "segment" => "SEG-PLANE", "name" => "平面旧段",
          "x" => 10, "y" => 20 },
        { "id" => "P-P2", "station" => "ST-201", "segment" => "SEG-PLANE", "name" => "平面旧段",
          "x" => 12, "y" => 22 },
        { "id" => "P-N1", "station" => "ST-202", "segment" => "SEG-NOH", "name" => "缺高段",
          "x" => 3, "y" => 4, "mileage" => 120 },
        { "id" => "P-N2", "station" => "ST-202", "segment" => "SEG-NOH", "name" => "缺高段",
          "x" => 4, "y" => 5, "mileage" => 125 },
        { "id" => "P-O1", "station" => "ST-203", "segment" => "SEG-OVER", "name" => "超限段",
          "x" => 3, "y" => 4, "height" => 90, "mileage" => 170 },
        { "id" => "P-O2", "station" => "ST-203", "segment" => "SEG-OVER", "name" => "超限段",
          "x" => 4, "y" => 5, "height" => 95, "mileage" => 205 },
        { "id" => "P-R1", "station" => "ST-204", "segment" => "SEG-RANGE", "name" => "范围更正段",
          "x" => 10, "y" => 30, "height" => 90, "mileage" => 170 },
        { "id" => "P-R2", "station" => "ST-204", "segment" => "SEG-RANGE", "name" => "范围更正段",
          "x" => 12, "y" => 32, "height" => 100, "mileage" => 185 }
      ]
    end

    def bulk_points(count: BULK_STATION_COUNT)
      Array.new(count) do |index|
        number = index + 1
        padded = format("%04d", number)
        station = format("W-%06d", number)
        segment = "SEG-BULK-#{padded}"
        [
          { "id" => "P-BK-#{padded}-1", "station" => station, "segment" => segment,
            "name" => "千工位批#{padded}", "x" => number % 10, "y" => number % 7,
            "height" => 90 + (number % 10), "mileage" => 100 + (number % 50) },
          { "id" => "P-BK-#{padded}-2", "station" => station, "segment" => segment,
            "name" => "千工位批#{padded}", "x" => (number % 10) + 2, "y" => (number % 7) + 2,
            "height" => 95 + (number % 10), "mileage" => 120 + (number % 50) }
        ]
      end.flatten
    end

    def v1_criteria_entries
      [
        criterion("SEG-A", "一号轨段", Dimension::WORK_ORDER_FULL,
                  x: [1, 5], y: [2, 7], height: [90, 99], mileage: [100, 140]),
        criterion("SEG-B", "二号轨段", Dimension::WORK_ORDER_FULL,
                  x: [2, 6], y: [3, 8], height: [91, 98], mileage: [160, 180]),
        criterion("SEG-PLANE", "平面旧段", Dimension::WORK_ORDER_PLANE,
                  x: [10, 13], y: [20, 23]),
        criterion("SEG-NOH", "缺高段", Dimension::WORK_ORDER_FULL,
                  x: [3, 5], y: [4, 6], height: [80, 110], mileage: [115, 130]),
        criterion("SEG-OVER", "超限段", Dimension::WORK_ORDER_FULL,
                  x: [3, 5], y: [4, 6], height: [80, 110], mileage: [160, 180]),
        criterion("SEG-RANGE", "范围更正段", Dimension::WORK_ORDER_FULL,
                  x: [10, 12], y: [30, 32], height: [85, 105], mileage: [160, 180])
      ] + bulk_criteria
    end

    def bulk_criteria(count: BULK_STATION_COUNT)
      Array.new(count) do |index|
        number = index + 1
        padded = format("%04d", number)
        criterion("SEG-BULK-#{padded}", "千工位批#{padded}", Dimension::WORK_ORDER_FULL,
                  x: [0, 100], y: [0, 100], height: [0, 200], mileage: [0, 500])
      end
    end

    def v1_packet
      sheet = SignOffSheet.new(
        "id" => "SIGN-20261211-ORIG",
        "kind" => "original",
        "approved" => true,
        "approval_id" => "APPR-ORIG-20261211",
        "issued_at" => "2026-12-11T07:30:00+08:00",
        "shift" => SHIFT,
        "entries" => v1_criteria_entries
      )
      joint = JointRange.new(
        "id" => "JOINT-20261211-A-B",
        "name" => "一号、二号轨段合签范围",
        "segments" => %w[SEG-A SEG-B],
        "intervals" => {
          Dimension::X => { "min" => 1, "max" => 6 },
          Dimension::Y => { "min" => 2, "max" => 8 },
          Dimension::HEIGHT => { "min" => 90, "max" => 99 },
          Dimension::MILEAGE => { "min" => 100, "max" => 180 }
        },
        "source" => "人工合签汇总（仅背景）"
      )
      Packet.new(
        "shift" => SHIFT,
        "points" => special_points_v1 + bulk_points,
        "sheets" => [sheet],
        "joint_ranges" => [joint]
      )
    end

    def v2_packet
      supplement_points = [
        { "id" => "P-N3", "station" => "ST-202", "segment" => "SEG-NOH", "name" => "缺高段",
          "x" => 4, "y" => 5, "height" => 92, "mileage" => 122,
          "source" => "获准补测原件" },
        { "id" => "P-O2-FIX", "station" => "ST-203", "segment" => "SEG-OVER", "name" => "超限段",
          "x" => 4, "y" => 5, "height" => 95, "mileage" => 175,
          "supersedes" => "P-O2", "source" => "获准更正原件" }
      ]

      approved_sheet = SignOffSheet.new(
        "id" => "SIGN-20261211-SUP-APPROVED",
        "kind" => "supplementary",
        "provenance" => "original",
        "approved" => true,
        "approval_id" => APPROVAL_ID,
        "issued_at" => "2026-12-11T16:20:00+08:00",
        "shift" => SHIFT,
        "entries" => [
          criterion("SEG-A", "一号轨段", Dimension::WORK_ORDER_FULL,
                    x: [1, 5], y: [2, 7], height: [90, 99], mileage: [100, 140],
                    sheet_id: "SIGN-20261211-SUP-APPROVED", approval_id: APPROVAL_ID),
          criterion("SEG-RANGE", "范围更正段", Dimension::WORK_ORDER_FULL,
                    x: [10, 12], y: [30, 32], height: [85, 105], mileage: [160, 190],
                    sheet_id: "SIGN-20261211-SUP-APPROVED", approval_id: APPROVAL_ID)
        ]
      )

      copy_sheet = SignOffSheet.new(
        "id" => "COPY-SIGN-20261211-01",
        "kind" => "supplementary",
        "provenance" => "copy",
        "approved" => false,
        "issued_at" => "2026-12-11T15:05:00+08:00",
        "shift" => SHIFT,
        "entries" => [
          criterion("SEG-A", "一号轨段", Dimension::WORK_ORDER_FULL,
                    x: [1, 5], y: [2, 7], height: [90, 99], mileage: [100, 160],
                    sheet_id: "COPY-SIGN-20261211-01")
        ]
      )

      Packet.new(
        "shift" => SHIFT,
        "points" => supplement_points,
        "sheets" => [approved_sheet, copy_sheet]
      )
    end

    def build_versions(builder: Builder.new)
      v1 = builder.build_initial(v1_packet, id: "1", title: "初版班报",
                                shift: SHIFT, created_at: V1_AT)
      v2 = builder.apply_supplement(v1, v2_packet, id: "2", title: "补签生效版",
                                    created_at: V2_AT)
      [v1, v2]
    end

    def criterion(segment, name, work_order, sheet_id: nil, approval_id: nil, **dimension_intervals)
      mapped = dimension_intervals.transform_keys(&:to_s).transform_values do |bounds|
        { "min" => bounds[0], "max" => bounds[1] }
      end
      SegmentCriterion.new(
        "segment" => segment,
        "name" => name,
        "work_order" => work_order,
        "intervals" => mapped,
        "sheet_id" => sheet_id,
        "approval_id" => approval_id
      )
    end
  end
end
