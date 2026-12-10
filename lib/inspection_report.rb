# frozen_string_literal: true

# 厂房巡检通行稽核报表引擎。
#
# 入口：
#   require "inspection_report"
#   packet = InspectionReport::Packet.load_dir("path/to/packet")
#   version = InspectionReport.build(packet, id: "1", shift: "2026-12-11 早班")
#   puts InspectionReport.render_text(version)
#
# 补签：
#   builder = InspectionReport::Builder.new
#   v1 = builder.build_initial(packet_v1, id: "1")
#   v2 = builder.apply_supplement(v1, packet_v2, id: "2")
#   diff = InspectionReport.diff(v1, v2)
#
# 持久化与重开：
#   store = InspectionReport::VersionStore::FileStore.new("report-store")
#   store.save(v1); store.save(v2)
#   reopened = store.open("2")
#   InspectionReport.diff(store.open("1"), reopened)
#
module InspectionReport
  VERSION = "1.0.0"

  require_relative "inspection_report/serialization"
  require_relative "inspection_report/dimension"
  require_relative "inspection_report/interval"
  require_relative "inspection_report/raw_point"
  require_relative "inspection_report/signoff"
  require_relative "inspection_report/evaluator"
  require_relative "inspection_report/report"
  require_relative "inspection_report/builder"
  require_relative "inspection_report/store"
  require_relative "inspection_report/diff"
  require_relative "inspection_report/render"
  require_relative "inspection_report/demo"

  class Error < StandardError; end

  # 从目录或 YAML 文件加载一个收件/补签数据包。
  def self.load_packet(path)
    Packet.load_any(path)
  end

  # 用完整数据包构建首版班报。
  def self.build(packet, id:, title: nil, shift: nil, created_at: nil)
    Builder.new.build_initial(packet, id: id, title: title, shift: shift, created_at: created_at)
  end

  # 在同一台账上应用补签数据包，生成只更正相关工位/测段的新版。
  def self.apply_supplement(builder, previous, supplement, id:, title: nil, created_at: nil)
    builder.apply_supplement(previous, supplement, id: id, title: title, created_at: created_at)
  end

  def self.diff(old_version, new_version)
    VersionDiff.new(old_version, new_version)
  end

  def self.render_text(version, verbose: false)
    Render.text(version, verbose: verbose)
  end

  def self.render_diff(diff)
    Render.diff_text(diff)
  end

  # 运行题面 canonical 千工位场景，返回 [v1, v2, diff]。
  def self.run_demo
    builder = Builder.new
    v1, v2 = DemoScenario.build_versions(builder: builder)
    [v1, v2, VersionDiff.new(v1, v2), builder]
  end
end
