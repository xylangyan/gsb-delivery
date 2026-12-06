#!/usr/bin/env ruby
# frozen_string_literal: true

# 离线登记实装核对（编排方）。
#
# 在同一份配法里枚举允许采用的选项组，对每个候选登记在可复跑的本地子进程
# 里依次验证三个阶段：
#
#   first  首轮按实际常量序列取用（两种顺序）
#   eager  整组 eager_load
#   reload 一次受控文件换版后的 unload/reload
#
# 每阶段查的都是实际常量及源文件和固定版本标记；external 场景下预先存在的
# 显式命名空间 Dock::Codecs 还要有同一个外部所有者，且换版后外部模块和它
# 已有的子规则不能被卸载。
#
# 输出：满足各阶段的最低费用登记、实际遮蔽清单，以及候选登记相对 live 规则
# 当前配置能否替换的判定（从实际来源和卸载归属解释）。
#
# 用法:
#   ruby extras/offline_registration_check/check.rb
#
# 设 KEEP_FIXTURES=1 可保留临时夹具目录以便检查。

require "fileutils"
require "json"
require "open3"
require "rbconfig"
require "tmpdir"

require_relative "fixtures"
require_relative "registration"

REPO_ROOT = File.expand_path("../..", __dir__)
LIB_DIR   = File.join(REPO_ROOT, "lib")
RUNNER    = File.join(__dir__, "runner.rb")

# --- 子进程驱动 -------------------------------------------------------------

#: (String, scenario: String, stage: String, order: Array[String], options: Array[String], mode: String, swap: bool) -> Hash
def run_stage(fixtures, scenario:, stage:, order:, options: [], mode: "candidate", swap: false)
  supplementary = options.find { Registration::OPTIONS[_1]&.key?("dir") }
  payload = JSON.dump(
    "fixtures" => fixtures,
    "scenario" => scenario,
    "stage" => stage,
    "order" => order,
    "mode" => mode,
    "swap" => swap,
    "supplementary_dir" => supplementary && Registration::OPTIONS[supplementary]["dir"],
    "collapse" => options.include?("collapse_main_codecs"),
    "ignore_check" => options.include?("ignore_misplaced_check"),
    "adopt_external" => options.include?("adopt_external_root")
  )
  out, err, status = Open3.capture3(RbConfig.ruby, "-I", LIB_DIR, RUNNER, payload)
  return { "runner_error" => err.strip } unless status.success?

  JSON.parse(out)
end

# --- 阶段判定（对照已签保留项） ----------------------------------------------

#: (Hash, Hash, String) -> Array[String]
def cpath_problems(got, want, cpath)
  return ["#{cpath} 未定义（#{got["error"]}）"] unless got && got["defined"]

  problems = []
  if got["source"] != want["source"]
    problems << "#{cpath} 实际来源 #{got["source"].inspect}，签署要求 #{want["source"].inspect}"
  end
  if got["version"] != want["version"]
    problems << "#{cpath} 版本标记 #{got["version"].inspect}，签署要求 #{want["version"].inspect}"
  end
  problems
end

#: (Hash, String, phase: String) -> Array[String]
def keep_item_problems(evidence, scenario, phase:)
  Registration::KEEP_ITEMS.flat_map do |cpath, pins|
    cpath_problems(evidence.dig("cpaths", cpath) || {}, pins.fetch(phase), cpath)
  end
end

#: (Hash, String) -> Array[String]
def external_namespace_problems(evidence, scenario)
  return [] unless scenario == "external"

  signature = Registration::EXTERNAL_NAMESPACE
  got = evidence.dig("cpaths", signature["cpath"]) || {}
  return ["#{signature["cpath"]} 未定义"] unless got["defined"]

  problems = []
  if got["owner"] != signature["owner"]
    problems << "#{signature["cpath"]} 所有者 #{got["owner"].inspect}，应为同一个外部所有者 #{signature["owner"].inspect}"
  end
  if got["owner_source"] != signature["owner_source"]
    problems << "#{signature["cpath"]} 所有者来源 #{got["owner_source"].inspect}，应为 #{signature["owner_source"].inspect}"
  end
  if got["external_rule"] != signature["external_rule"]
    problems << "#{signature["cpath"]} 缺少既有外部子规则 #{signature["external_rule"].inspect}"
  end
  problems
end

#: (Hash, String) -> Array[String]
def first_stage_problems(evidence, scenario)
  keep_item_problems(evidence, scenario, phase: "before") +
    external_namespace_problems(evidence, scenario)
end

#: (Hash, String) -> Array[String]
def eager_stage_problems(evidence, scenario)
  problems = first_stage_problems(evidence, scenario)
  if (error = evidence["eager_error"])
    problems << "整组 eager_load 报错：#{error}"
  end
  names = evidence["rule_names"]
  if names != Registration::EXPECTED_RULE_NAMES
    problems << "eager_load 后常量名集合 #{names.inspect} 与签署 #{Registration::EXPECTED_RULE_NAMES.inspect} 不一致"
  end
  problems
end

#: (Hash, String) -> Array[String]
def reload_stage_problems(evidence, scenario)
  before = evidence.fetch("before")
  after = evidence.fetch("after")

  problems = keep_item_problems(before, scenario, phase: "before")
  problems += keep_item_problems(after, scenario, phase: "after")
  problems += external_namespace_problems(after, scenario)

  if scenario == "external"
    cpath = Registration::EXTERNAL_NAMESPACE["cpath"]
    before_id = before.dig("cpaths", cpath, "object_id")
    after_id = after.dig("cpaths", cpath, "object_id")
    if before_id != after_id
      problems << "#{cpath} 是外部模块，换版后被卸载重建（object_id #{before_id} -> #{after_id}）"
    end
    if after["unloadable_cpaths"].include?(cpath)
      problems << "#{cpath} 的卸载归属落到了候选 loader（unloadable_cpaths 含 #{cpath}）"
    end
  end
  problems
end

STAGE_CHECKERS = {
  "first" => :first_stage_problems,
  "eager" => :eager_stage_problems,
  "reload" => :reload_stage_problems
}.freeze

# 对一份候选登记依次跑三个阶段（短路线：前一阶段不过就不浪费子进程）。
#
#: (String, Array[String], String) -> Hash
def evaluate(fixtures, options, scenario)
  # 上一组配法的 reload 阶段做过受控换版，先把夹具恢复成字节一致的初始
  # 状态，保证每组配法可复跑。
  Fixtures.write_all(fixtures)
  effective = scenario == "implicit" ? options - ["adopt_external_root"] : options
  result = { "scenario" => scenario, "options" => options, "stages" => {} }

  first = run_stage(fixtures, scenario: scenario, stage: "first", order: Registration::ORDER_A, options: effective)
  problems = first["runner_error"] ? [first["runner_error"]] : first_stage_problems(first["evidence"], scenario)
  result["stages"]["first"] = { "problems" => problems, "evidence" => first["evidence"] }
  return result unless problems.empty?

  eager = run_stage(fixtures, scenario: scenario, stage: "eager", order: Registration::ORDER_A, options: effective)
  problems = eager["runner_error"] ? [eager["runner_error"]] : eager_stage_problems(eager["evidence"], scenario)
  result["stages"]["eager"] = { "problems" => problems, "evidence" => eager["evidence"] }
  return result unless problems.empty?

  reload = run_stage(fixtures, scenario: scenario, stage: "reload", order: Registration::ORDER_A, options: effective, swap: true)
  problems = reload["runner_error"] ? [reload["runner_error"]] : reload_stage_problems(reload["evidence"], scenario)
  result["stages"]["reload"] = { "problems" => problems, "evidence" => reload["evidence"] }
  result
end

#: (Hash) -> bool
def feasible?(result)
  result["stages"].values.all? { _1["problems"].empty? } && result["stages"].key?("reload")
end

#: (Array[String]) -> Integer
def fee(options)
  options.sum { Registration::OPTIONS.fetch(_1)["fee"] }
end

# --- 枚举 -------------------------------------------------------------------

#: () -> Array[Array[String]]
def option_sets
  sets = []
  [false, true].each do |collapse|
    [false, true].each do |ignore|
      [nil, "supplementary_extra", "supplementary_extra_legacy"].each do |supplementary|
        [false, true].each do |adopt|
          set = []
          set << "collapse_main_codecs" if collapse
          set << "ignore_misplaced_check" if ignore
          set << supplementary if supplementary
          set << "adopt_external_root" if adopt
          sets << set
        end
      end
    end
  end
  sets
end

# --- 报告 -------------------------------------------------------------------

#: (Array[String]) -> String
def label(options)
  options.empty? ? "（不采用任何选项）" : options.join(" + ")
end

#: (Hash) -> String
def stage_summary(result)
  %w[first eager reload].map do |stage|
    if (entry = result["stages"][stage])
      entry["problems"].empty? ? "#{stage}✓" : "#{stage}✗"
    else
      "#{stage}-"
    end
  end.join(" ")
end

#: (Hash) -> String?
def first_problem(result)
  result["stages"].each_value do |entry|
    return entry["problems"].first unless entry["problems"].empty?
  end
  nil
end

Dir.mktmpdir("offline-registration-check-") do |fixtures|
  Fixtures.write_all(fixtures)
  fixtures_sticky = ENV["KEEP_FIXTURES"] ? File.join(Dir.pwd, "tmp_offline_registration_check") : nil
  if fixtures_sticky
    FileUtils.rm_rf(fixtures_sticky)
    FileUtils.cp_r(fixtures, fixtures_sticky)
    fixtures = fixtures_sticky
  end

  puts "夹具目录：#{fixtures}"
  puts

  # 枚举所有选项组合，两个场景各评一遍。
  results = {}
  option_sets.each do |options|
    results[options] = {
      "external" => evaluate(fixtures, options, "external"),
      "implicit" => evaluate(fixtures, options, "implicit")
    }
  end

  puts "== 候选登记枚举（#{option_sets.size} 组配法 × 2 个场景） =="
  puts
  results.each do |options, by_scenario|
    ext_ok = feasible?(by_scenario["external"])
    imp_ok = feasible?(by_scenario["implicit"])
    mark = ext_ok && imp_ok ? "可行" : "不可行"
    puts format("费用 %2d  %-4s  %s", fee(options), mark, label(options))
    puts "    external: #{stage_summary(by_scenario["external"])}  implicit: #{stage_summary(by_scenario["implicit"])}"
    unless ext_ok && imp_ok
      problem = first_problem(by_scenario["external"]) || first_problem(by_scenario["implicit"])
      puts "    首个问题：#{problem}"
    end
  end
  puts

  feasible_sets = results.keys.select do |options|
    feasible?(results[options]["external"]) && feasible?(results[options]["implicit"])
  end
  abort "没有任何登记满足各阶段" if feasible_sets.empty?

  min_fee = feasible_sets.map { fee(_1) }.min
  winners = feasible_sets.select { fee(_1) == min_fee }

  puts "== 最低费用登记 =="
  puts
  winners.each do |options|
    puts "费用 #{fee(options)}：#{label(options)}"
  end
  winner = winners.first
  puts

  # 首轮按不同顺序取用：对最终登记再跑一次相反顺序，证据必须一致。
  puts "== 首轮取用顺序核对（最终登记） =="
  puts
  Fixtures.write_all(fixtures)
  %w[external implicit].each do |scenario|
    effective = scenario == "implicit" ? winner - ["adopt_external_root"] : winner
    strip = ->(cpaths) { cpaths.transform_values { _1.except("object_id") } }
    order_a = strip.(results[winner][scenario]["stages"]["first"]["evidence"]["cpaths"])
    run_b = run_stage(fixtures, scenario: scenario, stage: "first", order: Registration::ORDER_B, options: effective)
    order_b = strip.(run_b.dig("evidence", "cpaths"))
    same = order_a == order_b
    puts "#{scenario}: 顺序 A 与顺序 B 的实际常量证据#{same ? "完全一致" : "不一致！"}"
    abort "首轮取用顺序影响了证据" unless same
  end
  puts

  # 实际遮蔽清单（来自 loader 的实际记录，而非静态推断）。
  puts "== 实际遮蔽清单（最终登记，external 场景） =="
  puts
  eager_evidence = results[winner]["external"]["stages"]["eager"]["evidence"]
  expected_cpaths = eager_evidence["all_expected_cpaths"]
  eager_evidence["shadowed_files"].each do |file|
    cpath = expected_cpaths[file]
    winner_source = eager_evidence.dig("cpaths", cpath, "source")
    puts "#{file}（#{cpath}）被 #{winner_source} 遮蔽"
  end
  puts "另：candidate/main/codecs/check.rb 按登记被 ignore（collapse 后位置不符，不计入遮蔽）。"
  reload_evidence = results[winner]["external"]["stages"]["reload"]["evidence"]
  if reload_evidence["after"]["shadowed_files"] == reload_evidence["before"]["shadowed_files"]
    puts "受控换版后遮蔽清单不变。"
  else
    abort "受控换版后遮蔽清单发生变化"
  end
  puts

  # 热重载才暴露的配法：首轮与整组 eager_load 都过，只有 reload 阶段拒绝。
  puts "== 只看首轮常量源会漏掉的配法 =="
  puts
  results.each do |options, by_scenario|
    by_scenario.each do |scenario, result|
      stages = result["stages"]
      next unless stages.dig("first", "problems")&.empty? && stages.dig("eager", "problems")&.empty?
      next if stages.dig("reload", "problems")&.empty?

      puts "#{label(options)}（#{scenario} 场景）：首轮与 eager_load 证据全部正常，reload 阶段才发现："
      stages["reload"]["problems"].each { puts "  - #{_1}" }
    end
  end
  puts

  # 与 live 规则当前配置对比。
  puts "== 与 live 规则当前配置的对比 =="
  puts
  Fixtures.write_all(fixtures)
  live_first = run_stage(fixtures, scenario: "external", stage: "first", order: Registration::ORDER_A, mode: "live")
  live_eager = run_stage(fixtures, scenario: "external", stage: "eager", order: Registration::ORDER_A, mode: "live")
  live_reload = run_stage(fixtures, scenario: "external", stage: "reload", order: Registration::ORDER_A, mode: "live", swap: false)
  candidate_reload = results[winner]["external"]["stages"]["reload"]["evidence"]

  live_names = live_eager.dig("evidence", "rule_names")
  candidate_names = eager_evidence["rule_names"]
  puts "常量名集合：live #{live_names.inspect}"
  puts "           候选 #{candidate_names.inspect}（#{live_names == candidate_names ? "相同" : "不同"}）"
  puts
  puts format("%-22s %-34s %-34s", "常量", "live 实际来源@版本", "候选实际来源@版本")
  Registration::KEEP_ITEMS.each_key do |cpath|
    live = live_first.dig("evidence", "cpaths", cpath)
    cand = candidate_reload.dig("after", "cpaths", cpath)
    puts format("%-22s %-34s %-34s", cpath, "#{live["source"]}@#{live["version"]}", "#{cand["source"]}@#{cand["version"]}")
  end
  puts
  cpath = Registration::EXTERNAL_NAMESPACE["cpath"]
  live_owned = live_reload.dig("evidence", "after", "unloadable_cpaths").include?(cpath)
  cand_owned = candidate_reload["after"]["unloadable_cpaths"].include?(cpath)
  live_id_stable = live_reload.dig("evidence", "before", "cpaths", cpath, "object_id") ==
                   live_reload.dig("evidence", "after", "cpaths", cpath, "object_id")
  cand_id_stable = candidate_reload["before"]["cpaths"][cpath]["object_id"] ==
                   candidate_reload["after"]["cpaths"][cpath]["object_id"]
  puts "#{cpath} 卸载归属：live 归 live loader？#{live_owned}；候选归候选 loader？#{cand_owned}"
  puts "#{cpath} 换版后对象保持：live #{live_id_stable}；候选 #{cand_id_stable}"
  puts
  if live_names == candidate_names && !cand_owned && cand_id_stable
    puts "结论：候选登记可以替换 live 当前配置。两者取得同样的名字；已签换的 Dock::Bin"
    puts "按计划从 #{Registration::KEEP_ITEMS["Dock::Bin"]["before"]["version"]} 换到 #{Registration::KEEP_ITEMS["Dock::Bin"]["after"]["version"]}，"
    puts "旧签的 Dock::Codecs::Check 仍来自同版本副本；预先存在的显式命名空间 #{cpath}"
    puts "在两边都由同一个外部所有者持有，换版后不被卸载。若候选改用 adopt_external_root"
    puts "（首轮来源完全相同），#{cpath} 的卸载归属会转给候选 loader，live 已启动的规则"
    puts "引擎手里的模块对象将在首次 reload 时被 unlink——名字相同、首轮来源相同，"
    puts "也不允许替换。"
  else
    puts "结论：候选登记不能替换 live 当前配置（见上方差异）。"
  end
ensure
  FileUtils.rm_rf(fixtures_sticky) if fixtures_sticky && !ENV["KEEP_FIXTURES"]
end
